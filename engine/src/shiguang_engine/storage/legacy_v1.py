import json
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from dataclasses import asdict
from hashlib import file_digest, sha256
from pathlib import Path

from .database import DATABASE, OBSERVATION_COLUMNS, Storage
from .legacy_evidence import REPORT, interval_evidence, project_intervals, session_associations
from .media import safe_path
from .migrations import LEGACY_OBSERVATION_COLUMNS, TARGET_VERSION, V2_METADATA_COLUMNS

LEGACY_COLUMNS = {
    "sessions": ("id", "at_ms", "source", "fps"),
    "events": ("id", "at_ms", "kind", "detail"),
    "observations": LEGACY_OBSERVATION_COLUMNS,
}
JSONL_NAMES = {
    "lifecycle.jsonl", "foreground-events.jsonl", "context-samples.jsonl",
    "observation-context.jsonl", "observation-continuation.jsonl", "uia-status.jsonl",
}
def _digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _row_digest(rows):
    digest = sha256()
    for row in rows:
        for value in row:
            data = value if isinstance(value, bytes) else repr(value).encode("utf-8")
            digest.update(f"{type(value).__name__}:{len(data)}:".encode())
            digest.update(data)
    return digest.hexdigest()


def _rows(connection, table):
    columns = ", ".join(LEGACY_COLUMNS[table])
    return connection.execute(f"SELECT {columns} FROM {table} ORDER BY id")


def _evidence_paths(root, *, include_png=False):
    for directory, subdirectories, names in os.walk(root, followlinks=False):
        parent = Path(directory)
        subdirectories[:] = sorted(
            name for name in subdirectories
            if (parent / name).resolve() == parent / name
        )
        for name in sorted(names):
            relative = (parent / name).relative_to(root)
            capture_image = (
                relative.parts[0].lower() == "images" or
                (len(relative.parts) > 2 and relative.parts[1].lower() == "images")
            )
            if name.lower() in JSONL_NAMES or (include_png and capture_image and name.lower().endswith(".png")):
                yield relative.as_posix()


class LegacyV1:
    def __init__(self, root: Path, *, workspace: Path):
        self.root = Path(root).resolve(strict=True)
        self.workspace = Path(workspace).resolve(strict=True)
        if self.workspace.is_relative_to(self.root):
            raise ValueError("Snapshot workspace must be outside the source")

    def _database_files(self):
        names = (DATABASE, f"{DATABASE}-wal", f"{DATABASE}-journal")
        manifest = {}
        for name in names:
            path = safe_path(self.root, name)
            if path.exists():
                before = path.stat()
                digest = _digest(path)
                after = path.stat()
                if (before.st_size, before.st_mtime_ns, before.st_ino) != (
                    after.st_size, after.st_mtime_ns, after.st_ino
                ):
                    raise RuntimeError("Legacy SQLite files changed during snapshot")
                manifest[name] = (after.st_ino, after.st_size, after.st_mtime_ns, digest)
        if DATABASE not in manifest or f"{DATABASE}-journal" in manifest:
            raise RuntimeError("A legacy SQLite database without a rollback journal is required")
        return manifest

    @contextmanager
    def snapshot(self):
        with tempfile.TemporaryDirectory(dir=self.workspace, prefix=".v1-snapshot-") as directory:
            candidate = Path(directory)
            before = self._database_files()
            for name, metadata in before.items():
                shutil.copyfile(safe_path(self.root, name), candidate / name)
                if _digest(candidate / name) != metadata[-1]:
                    raise RuntimeError("Legacy SQLite files changed during snapshot")
            if self._database_files() != before:
                raise RuntimeError("Legacy SQLite files changed during snapshot")
            path = candidate / DATABASE
            with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA query_only=ON")
                connection.execute("BEGIN")
                if connection.execute("PRAGMA user_version").fetchone()[0] != 1:
                    raise ValueError("Expected a v1 database")
                if [row[0] for row in connection.execute("PRAGMA integrity_check")] != ["ok"]:
                    raise RuntimeError("Legacy SQLite snapshot failed integrity_check")
                yield connection

    def get_observation(self, identifier: int) -> dict | None:
        with self.snapshot() as connection:
            row = connection.execute("SELECT * FROM observations WHERE id = ?", (identifier,)).fetchone()
            return dict(row) if row else None

    def observations(self, start_ms: int, end_ms: int) -> list[dict]:
        with self.snapshot() as connection:
            return [dict(row) for row in connection.execute("""
                SELECT * FROM observations WHERE start_ms >= ? AND start_ms < ? ORDER BY start_ms, id
            """, (start_ms, end_ms))]

    def evidence_files(self) -> dict[str, bytes]:
        return {
            relative: safe_path(self.root, relative).read_bytes()
            for relative in _evidence_paths(self.root)
        }

    def timeline(self, start_ms: int, end_ms: int) -> dict:
        with self.snapshot() as connection:
            events = connection.execute("SELECT id, kind, detail FROM events ORDER BY id")
            segments = project_intervals(interval_evidence(self.evidence_files(), events), start_ms, end_ms)
            frames = [dict(row) for row in connection.execute("""
                SELECT * FROM observations WHERE start_ms >= ? AND start_ms < ? ORDER BY start_ms, id
            """, (start_ms, end_ms))]
        return {"segments": segments, "gaps": [segment for segment in segments if segment.state == "unknown"],
                "frames": frames}


def _source_report(legacy, connection):
    tables = {
        table: {
            "count": connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0],
            "sha256": _row_digest(_rows(connection, table)),
        }
        for table in LEGACY_COLUMNS
    }
    files = {
        relative: _digest(safe_path(legacy.root, relative))
        for relative in _evidence_paths(legacy.root, include_png=True)
    }
    orphans = [list(row) for row in connection.execute("""
        SELECT observations.id, observations.session FROM observations
        LEFT JOIN sessions ON sessions.id = observations.session
        WHERE sessions.id IS NULL ORDER BY observations.id
    """)]
    missing, failed, anomalous, invalid_paths = [], [], [], []
    for row in _rows(connection, "observations"):
        try:
            path = safe_path(legacy.root, row["image"])
            if path.suffix.lower() not in {".png", ".jpg", ".jpeg"}:
                raise ValueError("Invalid legacy media extension")
        except (ValueError, OSError, TypeError):
            invalid_paths.append(row["id"])
        else:
            if path.is_file():
                files[row["image"]] = _digest(path)
            else:
                missing.append(row["id"])
        if row["error"] or str(row["status"]).lower() in {"error", "failed", "failure"}:
            failed.append(row["id"])
        dimensions_and_times = (row["width"], row["height"], row["start_ms"], row["end_ms"])
        if (any(not isinstance(value, int) for value in dimensions_and_times) or
                row["end_ms"] < row["start_ms"] or row["width"] <= 0 or row["height"] <= 0):
            anomalous.append(row["id"])
    identity = sha256(json.dumps([tables, files], sort_keys=True).encode()).hexdigest()
    evidence = legacy.evidence_files()
    for relative, content in evidence.items():
        if sha256(content).hexdigest() != files.get(relative):
            raise RuntimeError(f"Legacy evidence changed during migration: {relative}")
    sessions = {row[0] for row in connection.execute("SELECT id FROM sessions")}
    events = connection.execute("SELECT id, kind, detail FROM events ORDER BY id").fetchall()
    intervals = interval_evidence(evidence, events)
    first, last = connection.execute("""
        SELECT min(start_ms), max(max(start_ms + 1, end_ms)) FROM observations
        WHERE typeof(start_ms) = 'integer' AND typeof(end_ms) = 'integer'
    """).fetchone()
    starts = [segment.start_ms for segment in intervals]
    ends = [segment.end_ms for segment in intervals]
    if first is not None:
        starts.append(first)
        ends.append(last)
    return {
        "source_snapshot": identity, "tables": tables, "files": files, "orphan_observations": orphans,
        "missing_images": missing, "failed_observations": failed, "anomalous_observations": anomalous,
        "invalid_image_paths": invalid_paths,
        "evidence_sessions": {
            relative: session_associations(relative, content, sessions) for relative, content in evidence.items()
        },
        "timeline_evidence": [asdict(segment) for segment in intervals],
        "timeline_bounds": [min(starts), max(ends)] if starts else None,
        "legacy_frame_ids": [row[0] for row in connection.execute("SELECT id FROM observations ORDER BY id")],
        "archive_event_ids": [
            identifier for identifier, kind, _ in events
            if kind in {"frame_archive_pending", "frame_archive_unresolved", "orphan"}
        ],
    }


def _import(storage, source, report):
    with closing(storage._connect()) as connection, connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute("PRAGMA ignore_check_constraints=ON")
        connection.execute("BEGIN IMMEDIATE")
        for table, columns in LEGACY_COLUMNS.items():
            names = ", ".join(columns)
            parameters = ", ".join("?" for _ in columns)
            connection.executemany(f"INSERT INTO {table}({names}) VALUES ({parameters})", _rows(source, table))
        expected = [("observations", identifier, "sessions", 0) for identifier, _ in report["orphan_observations"]]
        actual = sorted(tuple(row) for row in connection.execute("PRAGMA foreign_key_check"))
        if actual != expected:
            raise RuntimeError("Imported foreign-key violations differ from the source")
        if [row[0] for row in connection.execute("PRAGMA integrity_check")] != ["ok"]:
            raise RuntimeError("Imported database failed integrity_check")
        for table, expected_table in report["tables"].items():
            count = connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            if count != expected_table["count"] or _row_digest(_rows(connection, table)) != expected_table["sha256"]:
                raise RuntimeError(f"Imported rows differ from the source: {table}")
        presence = " OR ".join(f"{column} IS NOT NULL" for column in V2_METADATA_COLUMNS)
        if connection.execute(f"SELECT 1 FROM observations WHERE {presence} LIMIT 1").fetchone():
            raise RuntimeError("Imported observations contain unexpected v2 metadata")
    storage.rebuild_fts()
    storage.check_fts_integrity()


def _verify_existing(target, report, source):
    previous = json.loads(safe_path(target, REPORT).read_text(encoding="utf-8"))
    if previous != report:
        raise FileExistsError("Target belongs to a different legacy snapshot")
    path = safe_path(target, DATABASE)
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as connection:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        if connection.execute("PRAGMA user_version").fetchone()[0] not in (2, 3, 4, 5, TARGET_VERSION):
            raise RuntimeError("Existing migration target has the wrong schema version")
        for table, columns in LEGACY_COLUMNS.items():
            names = ", ".join(columns)
            for row in _rows(source, table):
                existing = connection.execute(f"SELECT {names} FROM {table} WHERE id IS ?", (row["id"],)).fetchone()
                if existing != tuple(row):
                    raise RuntimeError(f"Existing target differs from migrated source: {table}/{row['id']}")
    for relative, digest in report["files"].items():
        if _digest(safe_path(target, relative)) != digest:
            raise RuntimeError(f"Existing target file differs from the source: {relative}")
    verified = Storage(target)
    try:
        verified.check_fts_integrity()
    finally:
        verified.close()


def migrate_v1(source: Path, target: Path) -> dict:
    target = Path(target).absolute()
    root = Path(source).resolve(strict=True)
    if target.resolve().is_relative_to(root) or root.is_relative_to(target.resolve()):
        raise ValueError("Migration source and target must be separate")
    target.parent.mkdir(parents=True, exist_ok=True)
    legacy = LegacyV1(root, workspace=target.parent)
    with legacy.snapshot() as connection:
        report = _source_report(legacy, connection)
        if target.exists() or target.is_symlink():
            if not target.is_dir() or not safe_path(target, REPORT).is_file():
                raise FileExistsError(target)
            _verify_existing(target, report, connection)
            return report
        with tempfile.TemporaryDirectory(dir=target.parent, prefix=".v1-migration-") as directory:
            stage = Path(directory) / "data"
            storage = Storage(stage)
            try:
                _import(storage, connection, report)
                for relative, digest in report["files"].items():
                    destination = safe_path(stage, relative)
                    if destination.exists() and _digest(destination) != digest:
                        raise RuntimeError(f"Migration file collides with another destination: {relative}")
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(safe_path(root, relative), destination)
                    if _digest(destination) != digest:
                        raise RuntimeError(f"Legacy file changed during migration: {relative}")
                if _source_report(legacy, connection) != report:
                    raise RuntimeError("Legacy evidence changed during migration")
                safe_path(stage, REPORT).write_text(
                    json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8",
                )
            finally:
                storage.close()
            if target.exists() or target.is_symlink():
                raise FileExistsError(target)
            stage.rename(target)
        return report
