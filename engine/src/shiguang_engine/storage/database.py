import json
import os
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict, fields
from datetime import date, datetime, time, timedelta
from hashlib import sha256
from pathlib import Path
from threading import Condition, Lock, RLock, get_ident, local
from uuid import uuid4
from weakref import WeakValueDictionary
from zoneinfo import ZoneInfo

from ..contracts import Frame, Observation, Page, SearchHit, Segment
from .crypto import MediaKeyUnavailable
from .legacy_evidence import REPORT, project_intervals
from .media import Media, safe_path
from . import migrations

DATABASE = "context.sqlite3"
OBSERVATION_COLUMNS = tuple(field.name for field in fields(Observation))
FRAME_COLUMNS = (
    "id", "start_ms", "end_ms", "width", "height", "status", "app_name", "window_title",
    "display", "capture_level", "media_state",
)
SEGMENT_COLUMNS = ("id", "start_ms", "end_ms", "app_name", "window_title")
SEARCH_FIELDS = {"app_name": "app", "window_title": "title", "ui_text": "uia", "text": "ocr"}
TELEMETRY_EVENT_KINDS = (
    "frame_backend", "foreground_unknown", "uia_result", "ocr_backend",
    "grab_fallback", "ocr_skipped_memory_pressure",
)
SCHEMA = migrations.FRESH_SCHEMA
_locks = WeakValueDictionary()
_lock_registry = Lock()


class _MaintenanceGate:
    """Allow concurrent readers, with a writer barrier used by destructive maintenance."""

    def __init__(self):
        self._condition = Condition(Lock())
        self._readers = 0
        self._writer = None
        self._write_depth = 0
        self._waiting_writers = 0

    def acquire_read(self):
        current = get_ident()
        with self._condition:
            if self._writer == current:
                return
            while self._writer is not None or self._waiting_writers:
                self._condition.wait()
            self._readers += 1

    def release_read(self):
        current = get_ident()
        with self._condition:
            if self._writer == current:
                return
            self._readers -= 1
            if self._readers == 0:
                self._condition.notify_all()

    def acquire_write(self):
        current = get_ident()
        with self._condition:
            if self._writer == current:
                self._write_depth += 1
                return
            self._waiting_writers += 1
            try:
                while self._writer is not None or self._readers:
                    self._condition.wait()
                self._writer = current
                self._write_depth = 1
            finally:
                self._waiting_writers -= 1

    def release_write(self):
        with self._condition:
            if self._writer != get_ident():
                raise RuntimeError("Maintenance lock is not held by this thread")
            self._write_depth -= 1
            if self._write_depth == 0:
                self._writer = None
                self._condition.notify_all()


class _GuardedConnection:
    """A sqlite3 connection that releases its shared maintenance lock on close."""

    def __init__(self, connection, release):
        object.__setattr__(self, "_connection", connection)
        object.__setattr__(self, "_release", release)
        object.__setattr__(self, "_closed", False)

    def __getattr__(self, name):
        return getattr(self._connection, name)

    def __setattr__(self, name, value):
        if name in {"row_factory", "text_factory", "isolation_level"}:
            setattr(self._connection, name, value)
            return
        object.__setattr__(self, name, value)

    def __enter__(self):
        self._connection.__enter__()
        return self

    def __exit__(self, exc_type, exc, traceback):
        return self._connection.__exit__(exc_type, exc, traceback)

    def close(self):
        if self._closed:
            return
        object.__setattr__(self, "_closed", True)
        self._release()


class _PooledEntry:
    __slots__ = ("connection", "generation", "active", "pooled")

    def __init__(self, connection, generation, *, active, pooled):
        self.connection = connection
        self.generation = generation
        self.active = active
        self.pooled = pooled


def day_bounds(day: str, timezone: str) -> tuple[int, int]:
    local_day = date.fromisoformat(day)
    zone = ZoneInfo(timezone)
    start = datetime.combine(local_day, time.min, zone)
    end = datetime.combine(local_day + timedelta(days=1), time.min, zone)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def _cursor_key(cursor, criteria, limit, *, identifier_type=int):
    if not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100")
    fingerprint = sha256(json.dumps(criteria).encode()).hexdigest()
    if cursor is None:
        return fingerprint, None
    try:
        token, start, identifier = cursor.split(".", 2)
        if token == fingerprint:
            return fingerprint, (int(start), identifier_type(identifier))
    except ValueError:
        pass
    raise ValueError("Invalid cursor for this query")


def _frame(row):
    return Frame(row["id"], row["start_ms"], row["end_ms"], row["width"], row["height"],
                 row["status"], row["app_name"], row["window_title"], row["display"],
                 row["capture_level"], row["media_state"])


class Storage:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = safe_path(self.root, DATABASE)
        self.media = Media(self.root)
        self.media_write_hook = None
        self._legacy_cache = None
        self._legacy_cache_lock = Lock()
        self._pool_lock = RLock()
        self._read_local = local()
        self._read_entries: set[_PooledEntry] = set()
        self._writer_entry: _PooledEntry | None = None
        self._generation = 0
        self._maintenance_depth = 0
        with _lock_registry:
            self._writer = _locks.setdefault(self.path, RLock())
        self._maintenance_gate = _MaintenanceGate()
        with self._writer, closing(self._connect()) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version == 0 and not connection.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                connection.executescript(SCHEMA)
            else:
                migrations.migrate(connection)
            if connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise RuntimeError("SQLite WAL could not be enabled")

    def _open_connection(self, *, read=False):
        mode = "ro" if read else "rwc"
        connection = sqlite3.connect(
            f"{self.path.as_uri()}?mode={mode}", uri=True, timeout=5, check_same_thread=False,
        )
        try:
            connection.row_factory = sqlite3.Row
            for pragma in (
                "PRAGMA foreign_keys=ON",
                "PRAGMA busy_timeout=5000",
                "PRAGMA synchronous=NORMAL",
                "PRAGMA cache_size=-32768",
                "PRAGMA temp_store=MEMORY",
            ):
                connection.execute(pragma)
            try:
                connection.execute("PRAGMA mmap_size=268435456")
            except sqlite3.Error:
                pass
            if read:
                connection.execute("PRAGMA query_only=ON")
        except Exception:
            connection.close()
            raise
        return connection

    def _close_entry_locked(self, entry: _PooledEntry):
        connection, entry.connection = entry.connection, None
        if connection is not None:
            try:
                connection.close()
            except sqlite3.Error:
                pass
        self._read_entries.discard(entry)
        if self._writer_entry is entry:
            self._writer_entry = None

    def _acquire_read_entry(self):
        slot = getattr(self._read_local, "entries", None)
        if slot is None:
            slot = []
            self._read_local.entries = slot
        with self._pool_lock:
            slot[:] = [entry for entry in slot if entry.connection is not None]
            if self._maintenance_depth == 0:
                for entry in slot:
                    if (not entry.active and entry.pooled
                            and entry.generation == self._generation):
                        entry.active = True
                        return entry
        connection = self._open_connection(read=True)
        with self._pool_lock:
            entry = _PooledEntry(
                connection, self._generation, active=True,
                pooled=self._maintenance_depth == 0,
            )
            self._read_entries.add(entry)
            slot.append(entry)
            return entry

    def _acquire_writer_entry(self):
        with self._pool_lock:
            entry = self._writer_entry
            if (entry is not None and entry.connection is not None
                    and not entry.active and entry.pooled
                    and entry.generation == self._generation
                    and self._maintenance_depth == 0):
                entry.active = True
                return entry
        connection = self._open_connection(read=False)
        with self._pool_lock:
            entry = _PooledEntry(
                connection, self._generation, active=True,
                pooled=self._maintenance_depth == 0,
            )
            current = self._writer_entry
            if (current is None or current.connection is None
                    or (not current.active and not current.pooled)):
                self._writer_entry = entry
            else:
                entry.pooled = False
            return entry

    def _release_read_entry(self, entry: _PooledEntry):
        with self._pool_lock:
            if entry.connection is not None:
                try:
                    if entry.connection.in_transaction:
                        entry.connection.rollback()
                except sqlite3.Error:
                    entry.pooled = False
            entry.active = False
            stale = (
                not entry.pooled
                or self._maintenance_depth > 0
                or entry.generation != self._generation
            )
            if stale:
                self._close_entry_locked(entry)
        self._maintenance_gate.release_read()

    def _release_writer_entry(self, entry: _PooledEntry):
        with self._pool_lock:
            if entry.connection is not None:
                try:
                    if entry.connection.in_transaction:
                        entry.connection.rollback()
                except sqlite3.Error:
                    entry.pooled = False
            entry.active = False
            stale = (
                not entry.pooled
                or self._maintenance_depth > 0
                or entry.generation != self._generation
            )
            if stale:
                self._close_entry_locked(entry)
        self._maintenance_gate.release_read()
        self._writer.release()

    def _close_idle_connections(self):
        with self._pool_lock:
            for entry in list(self._read_entries):
                if not entry.active:
                    self._close_entry_locked(entry)
                else:
                    entry.pooled = False
            entry = self._writer_entry
            if entry is not None:
                if not entry.active:
                    self._close_entry_locked(entry)
                else:
                    entry.pooled = False

    def _enter_maintenance(self):
        with self._pool_lock:
            self._maintenance_depth += 1
            self._generation += 1
        self._close_idle_connections()

    def _leave_maintenance(self):
        with self._pool_lock:
            self._maintenance_depth -= 1
            finished = self._maintenance_depth == 0
            if finished:
                self._generation += 1
        if finished:
            self._close_idle_connections()

    def _connect(self, *, read=False):
        if not read:
            self._writer.acquire()
        self._maintenance_gate.acquire_read()
        try:
            entry = self._acquire_read_entry() if read else self._acquire_writer_entry()
        except Exception:
            self._maintenance_gate.release_read()
            if not read:
                self._writer.release()
            raise
        release = (
            (lambda: self._release_read_entry(entry)) if read
            else (lambda: self._release_writer_entry(entry))
        )
        return _GuardedConnection(entry.connection, release)

    @contextmanager
    def maintenance(self):
        self._enter_maintenance()
        try:
            self._maintenance_gate.acquire_write()
            try:
                yield
            finally:
                self._maintenance_gate.release_write()
        finally:
            self._leave_maintenance()

    def close(self):
        """Close idle pooled connections while keeping the storage lazily reopenable."""

        with self._pool_lock:
            self._generation += 1
            for entry in list(self._read_entries):
                if not entry.active:
                    self._close_entry_locked(entry)
                else:
                    entry.pooled = False
            if self._writer_entry is not None:
                if not self._writer_entry.active:
                    self._close_entry_locked(self._writer_entry)
                else:
                    self._writer_entry.pooled = False

    def rebuild_empty(self, *, preserve_maintenance_jobs=()):
        """Replace the database with a brand-new empty one, removing WAL residues."""

        with self._writer, self.maintenance():
            try:
                with closing(self._connect()) as connection:
                    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            temporary = self.root / f".{DATABASE}.{uuid4().hex}.tmp"
            try:
                raw = sqlite3.connect(temporary)
                try:
                    raw.executescript(migrations.FRESH_SCHEMA)
                    for job in preserve_maintenance_jobs:
                        raw.execute(
                            """INSERT INTO maintenance_jobs(
                                   job_id, kind, state, scope, timezone, cutoff_ms, start_ms, end_ms,
                                   phase, started_ms, finished_ms, error_code, result_json
                               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (
                                job["job_id"], job["kind"], job["state"], job.get("scope"),
                                job.get("timezone"), job.get("cutoff_ms"), job.get("start_ms"),
                                job.get("end_ms"), job.get("phase"), job["started_ms"],
                                job.get("finished_ms"), job.get("error_code"), job.get("result_json"),
                            ),
                        )
                    raw.commit()
                finally:
                    raw.close()
                for suffix in ("-wal", "-shm", "-journal"):
                    Path(f"{self.path}{suffix}").unlink(missing_ok=True)
                os.replace(temporary, self.path)
                temporary = None
                with closing(sqlite3.connect(self.path)) as connection:
                    if connection.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() != "wal":
                        raise RuntimeError("SQLite WAL could not be enabled after rebuild")
            finally:
                if temporary is not None:
                    try:
                        temporary.unlink(missing_ok=True)
                    except OSError:
                        pass
            with self._legacy_cache_lock:
                self._legacy_cache = None
            self.media.clear_cache()

    @contextmanager
    def write(self):
        with self._writer, closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            yield connection

    def compact_storage(self, *, telemetry_before_ms: int | None = None,
                        telemetry_kinds=TELEMETRY_EVENT_KINDS,
                        vacuum: bool = False) -> dict:
        """Prune old high-frequency telemetry and optionally compact the database."""

        if telemetry_before_ms is not None and type(telemetry_before_ms) is not int:
            raise ValueError("telemetry_before_ms must be an integer")
        kinds = tuple(telemetry_kinds)
        removed = 0
        optimized = False
        checkpointed = False
        with self._writer, self.maintenance():
            if telemetry_before_ms is not None and kinds:
                placeholders = ", ".join("?" for _ in kinds)
                with self.write() as connection:
                    removed = connection.execute(
                        f"DELETE FROM events WHERE at_ms < ? AND kind IN ({placeholders})",
                        (telemetry_before_ms, *kinds),
                    ).rowcount
                    if removed:
                        connection.execute(
                            "INSERT INTO observations_fts(observations_fts) VALUES ('optimize')"
                        )
                        optimized = True
            if vacuum:
                with closing(self._connect()) as connection:
                    try:
                        row = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                        checkpointed = bool(row is None or row[0] == 0)
                    except sqlite3.Error:
                        checkpointed = False
                    connection.isolation_level = None
                    connection.execute("PRAGMA incremental_vacuum")
                    connection.execute("VACUUM")
                    try:
                        row = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                        checkpointed = bool(row is None or row[0] == 0)
                    except sqlite3.Error:
                        pass
        return {
            "events_deleted": removed,
            "fts_optimized": optimized,
            "vacuumed": bool(vacuum),
            "checkpointed": checkpointed,
        }

    def add_session(self, identifier: str, at_ms: int, source: str, fps: int):
        with self.write() as connection:
            connection.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)", (identifier, at_ms, source, fps))

    def add_event(self, at_ms: int, kind: str, detail: str) -> int:
        with self.write() as connection:
            return connection.execute(
                "INSERT INTO events(at_ms, kind, detail) VALUES (?, ?, ?)", (at_ms, kind, detail)
            ).lastrowid

    def add_observation(self, observation: Observation) -> int:
        return self._insert_observation(None, observation)

    def _insert_observation(self, connection, observation: Observation) -> int:
        if observation.image is not None:
            safe_path(self.root, observation.image)
        elif observation.width is not None or observation.height is not None:
            raise ValueError("Image-free observations cannot carry dimensions")
        values = asdict(observation)
        columns = ", ".join(OBSERVATION_COLUMNS)
        parameters = ", ".join(f":{column}" for column in OBSERVATION_COLUMNS)
        if connection is None:
            with self.write() as opened:
                return opened.execute(
                    f"INSERT INTO observations({columns}) VALUES ({parameters})", values
                ).lastrowid
        else:
            return connection.execute(f"INSERT INTO observations({columns}) VALUES ({parameters})", values).lastrowid

    def record_frame(self, image, *, session: str, display: str, start_ms: int, end_ms=None, **metadata) -> int:
        saved = None
        with self._writer:
            end = start_ms if end_ms is None else end_ms
            if image is None:
                metadata.setdefault("media_state", "not_saved")
                return self.add_observation(Observation(
                    None, session, display, None, start_ms, end, None, None, **metadata
                ))
            metadata.setdefault("media_state", "available")
            try:
                saved = self.media.save(image, start_ms)
            except MediaKeyUnavailable:
                metadata["media_state"] = "unavailable"
            if saved is None:
                return self.add_observation(Observation(
                    None, session, display, None, start_ms, end, None, None, **metadata
                ))
            observation = Observation(
                None, session, display, saved.relative, start_ms, end, image.width, image.height, **metadata
            )
            with self.write() as connection:
                identifier = self._insert_observation(connection, observation)
                connection.execute(
                    """INSERT INTO media_assets(
                           observation_id, relative_path, created_ms, bytes, key_id, state
                       ) VALUES (?, ?, ?, ?, ?, 'available')
                       ON CONFLICT(relative_path) DO UPDATE SET
                           observation_id=excluded.observation_id,
                           created_ms=excluded.created_ms,
                           bytes=excluded.bytes,
                           key_id=excluded.key_id,
                           state='available'""",
                    (identifier, saved.relative, start_ms, saved.bytes, saved.key_id),
                )
        hook = self.media_write_hook
        if saved is not None and hook is not None:
            try:
                hook(saved.relative, saved.bytes)
            except Exception:
                pass
        return identifier

    def register_media_asset(self, observation_id, relative, *, created_ms: int, bytes_count: int,
                             key_id=None, state="available"):
        with self.write() as connection:
            connection.execute(
                """INSERT INTO media_assets(
                       observation_id, relative_path, created_ms, bytes, key_id, state
                   ) VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(relative_path) DO UPDATE SET
                       observation_id=COALESCE(excluded.observation_id, media_assets.observation_id),
                       created_ms=CASE WHEN excluded.state = 'available' THEN excluded.created_ms
                                       ELSE media_assets.created_ms END,
                       bytes=CASE WHEN excluded.state = 'available' THEN excluded.bytes
                                  ELSE media_assets.bytes END,
                       key_id=COALESCE(excluded.key_id, media_assets.key_id),
                       state=CASE WHEN media_assets.state = 'expired' THEN media_assets.state
                                  ELSE excluded.state END""",
                (observation_id, relative, created_ms, bytes_count, key_id, state),
            )

    def media_assets(self, *, states=None, created_before: int | None = None) -> list[dict]:
        query = "SELECT * FROM media_assets"
        clauses = []
        parameters: list = []
        if states is not None:
            states = tuple(states)
            if not states:
                return []
            clauses.append(f"state IN ({', '.join('?' for _ in states)})")
            parameters.extend(states)
        if created_before is not None:
            clauses.append("created_ms < ?")
            parameters.append(int(created_before))
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY created_ms, id"
        with closing(self._connect(read=True)) as connection:
            return [dict(row) for row in connection.execute(query, parameters)]

    def media_asset_summary(self) -> dict[str, tuple[int, int]]:
        with closing(self._connect(read=True)) as connection:
            rows = connection.execute(
                """SELECT state, COUNT(*) AS count, COALESCE(SUM(bytes), 0) AS total_bytes
                   FROM media_assets
                   GROUP BY state"""
            ).fetchall()
        return {
            row["state"]: (int(row["count"]), int(row["total_bytes"]))
            for row in rows
        }

    def orphan_frames(self) -> list[str]:
        with self._writer, closing(self._connect(read=True)) as connection:
            registered = set()
            for row in connection.execute("SELECT image FROM observations"):
                if row["image"] is None:
                    continue
                try:
                    registered.add(safe_path(self.root, row["image"]))
                except (ValueError, OSError, TypeError):
                    continue
            return [
                path.relative_to(self.root).as_posix()
                for pattern in ("*.jpg", "*.jpeg", "*.png", "*.sgimg")
                for path in sorted((self.root / "frames").glob(f"*/*/*/{pattern}"))
                if safe_path(self.root, path.relative_to(self.root).as_posix()).is_file()
                and path.resolve() not in registered
            ]

    def rebuild_fts(self):
        with self.write() as connection:
            connection.execute("INSERT INTO observations_fts(observations_fts) VALUES ('rebuild')")

    def check_fts_integrity(self):
        with self.write() as connection:
            connection.execute("INSERT INTO observations_fts(observations_fts, rank) VALUES ('integrity-check', 1)")
        return True

    def get_observation(self, identifier: int) -> Observation | None:
        with closing(self._connect(read=True)) as connection:
            row = connection.execute("SELECT * FROM observations WHERE id = ?", (identifier,)).fetchone()
            return Observation(**dict(row)) if row else None

    def observation_context(self, identifier: int, *, neighbors: int = 2) -> list[Observation]:
        if not 0 <= neighbors <= 100:
            raise ValueError("neighbors must be between 0 and 100")
        with closing(self._connect(read=True)) as connection:
            connection.execute("BEGIN")
            row = connection.execute("SELECT * FROM observations WHERE id = ?", (identifier,)).fetchone()
            if row is None:
                return []
            parameters = (row["session"], row["display"], row["start_ms"], identifier, neighbors)
            previous = connection.execute("""
                SELECT * FROM observations WHERE session = ? AND display = ? AND (start_ms, id) < (?, ?)
                ORDER BY start_ms DESC, id DESC LIMIT ?
            """, parameters).fetchall()
            following = connection.execute("""
                SELECT * FROM observations WHERE session = ? AND display = ? AND (start_ms, id) > (?, ?)
                ORDER BY start_ms, id LIMIT ?
            """, parameters).fetchall()
            return [Observation(**dict(item)) for item in [*reversed(previous), row, *following]]

    def _rows(self, *, start_ms=None, end_ms=None, app_name=None, after=None, take=None, query=None, literal=False,
              columns=None):
        filters, parameters = [], []
        projection = ", ".join(f"observations.{column}" for column in columns) if columns else "observations.*"
        join = ""
        for condition, value in (
            ("start_ms >= ?", start_ms), ("start_ms < ?", end_ms), ("app_name = ?", app_name)
        ):
            if value is not None:
                filters.append(condition)
                parameters.append(value)
        if after is not None:
            filters.append("(start_ms, id) > (?, ?)")
            parameters.extend(after)
        if query is not None:
            if len(query) >= 3 and not literal and "\0" not in query:
                marker = uuid4().hex
                highlighted = ", ".join(
                    f"highlight(observations_fts, {index}, '{marker}', '') AS matched_{field}"
                    for index, field in enumerate(SEARCH_FIELDS)
                )
                projection += f", {highlighted}, '{marker}' AS highlight_marker"
                join = " JOIN observations_fts ON observations_fts.rowid = observations.id"
                filters = [condition.replace("app_name = ?", "observations.app_name = ?") for condition in filters]
                filters.append("observations_fts MATCH ?")
                parameters.append('"' + query.replace('"', '""') + '"')
            elif "\0" in query:
                filters.append("(" + " OR ".join(f"instr({field}, ?) > 0" for field in SEARCH_FIELDS) + ")")
                parameters.extend([query] * len(SEARCH_FIELDS))
            else:
                pattern = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                filters.append("(" + " OR ".join(f"{field} LIKE ? ESCAPE '\\'" for field in SEARCH_FIELDS) + ")")
                parameters.extend([f"%{pattern}%"] * len(SEARCH_FIELDS))
        where = " WHERE " + " AND ".join(filters) if filters else ""
        limit = " LIMIT ?" if take is not None else ""
        if take is not None:
            parameters.append(take)
        with closing(self._connect(read=True)) as connection:
            return connection.execute(
                f"SELECT {projection} FROM observations{join}{where} ORDER BY start_ms, id{limit}", parameters
            ).fetchall()

    def _page(self, kind, transform, *, start_ms=None, end_ms=None, app_name=None, cursor=None, limit=50,
              query=None, literal=False, date=None, timezone="UTC", columns=None):
        if date is not None:
            if start_ms is not None or end_ms is not None:
                raise ValueError("Specify either a date or UTC bounds")
            start_ms, end_ms = day_bounds(date, timezone)
        fingerprint, after = _cursor_key(cursor, (kind, start_ms, end_ms, app_name, query, literal), limit)
        rows = self._rows(start_ms=start_ms, end_ms=end_ms, app_name=app_name, after=after,
                          take=limit + 1, query=query, literal=literal, columns=columns)
        next_cursor = None
        if len(rows) > limit:
            last = rows[limit - 1]
            next_cursor = f"{fingerprint}.{last['start_ms']}.{last['id']}"
        return Page([transform(row) for row in rows[:limit]], next_cursor)

    def frames(self, **filters) -> Page[Frame]:
        return self._page("frames", _frame, columns=FRAME_COLUMNS, **filters)

    def search_observations(self, query: str, *, literal=False, **filters) -> Page[SearchHit]:
        if not query:
            raise ValueError("Search query cannot be empty")
        ascii_lower = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")

        def match(row):
            for column, source in SEARCH_FIELDS.items():
                text = row[column] or ""
                if "highlight_marker" in row.keys():
                    marked = row[f"matched_{column}"] or ""
                    position = marked.find(row["highlight_marker"])
                elif "\0" in query:
                    position = text.find(query)
                else:
                    position = text.translate(ascii_lower).split("\0", 1)[0].find(query.translate(ascii_lower))
                if position >= 0:
                    return SearchHit(_frame(row), source, text[max(position - 35, 0):position + len(query) + 65])
            raise RuntimeError("SQLite search returned a row without a matching field")

        return self._page("search", match, query=query, literal=literal, **filters)

    @contextmanager
    def scoped_observations(self, start_ms, end_ms, *, query=None, permissions=None):
        columns = "id, start_ms, end_ms, app_name, window_title, status, display, capture_level, media_state"
        parameters = []
        if query is not None:
            for field, permission in (("window_title", "titles"), ("ui_text", "uia"), ("text", "ocr")):
                if permissions is None or permissions[permission]:
                    columns += f", instr(lower({field}), lower(?)) > 0 AS hit_{field}"
                    parameters.append(query)
                else:
                    columns += f", 0 AS hit_{field}"
            if permissions is None:
                columns += ", instr(lower(COALESCE(ui_text, '')), lower(?)) > 0 AS hit_ui"
                columns += ", instr(lower(text), lower(?)) > 0 AS hit_ocr"
                parameters.extend([query, query])
        parameters.extend((end_ms, start_ms, start_ms))
        with closing(self._connect(read=True)) as connection:
            yield connection.execute(
                f"""SELECT {columns} FROM observations
                    WHERE start_ms < ? AND (start_ms >= ? OR end_ms > ?)
                    ORDER BY start_ms, id""",
                parameters,
            )

    def observation_texts(self, identifiers) -> dict[int, dict]:
        identifiers = tuple(identifiers)
        if not identifiers:
            return {}
        placeholders = ", ".join("?" for _ in identifiers)
        with closing(self._connect(read=True)) as connection:
            rows = connection.execute(
                f"SELECT id, start_ms, app_name, window_title, status, ui_text, text "
                f"FROM observations WHERE id IN ({placeholders})",
                identifiers,
            )
            return {row["id"]: dict(row) for row in rows}

    def observation_excerpts(self, identifiers, *, length=320) -> dict[int, tuple[int, str]]:
        identifiers = tuple(identifiers)
        if not identifiers:
            return {}
        placeholders = ", ".join("?" for _ in identifiers)
        with closing(self._connect(read=True)) as connection:
            rows = connection.execute(
                f"SELECT id, text FROM observations WHERE status = 'done' AND id IN ({placeholders})",
                identifiers,
            )
            return {identifier: (len(text), text[:length]) for identifier, text in rows}

    def _legacy_report(self):
        report_path = safe_path(self.root, REPORT)
        try:
            stat = report_path.stat()
        except FileNotFoundError:
            with self._legacy_cache_lock:
                self._legacy_cache = None
            return {}
        signature = (stat.st_mtime_ns, stat.st_size)
        with self._legacy_cache_lock:
            if self._legacy_cache and self._legacy_cache[0] == signature:
                return self._legacy_cache[1]
        legacy = json.loads(report_path.read_text(encoding="utf-8"))
        with self._legacy_cache_lock:
            self._legacy_cache = (signature, legacy)
        return legacy

    def legacy_timeline(self, start_ms, end_ms):
        legacy = self._legacy_report()
        bounds = legacy.get("timeline_bounds")
        if bounds:
            start, end = max(start_ms, bounds[0]), min(end_ms, bounds[1])
            if start < end:
                evidence = [Segment(**record) for record in legacy["timeline_evidence"]]
                return project_intervals(evidence, start, end), set(legacy.get("legacy_frame_ids", ()))
        return [], set(legacy.get("legacy_frame_ids", ()))

    def timeline_day(self, *, date=None, timezone="UTC", start_ms=None, end_ms=None) -> tuple[list[Segment], list[Frame]]:
        if date is not None:
            if start_ms is not None or end_ms is not None:
                raise ValueError("Specify either a date or UTC bounds")
            start_ms, end_ms = day_bounds(date, timezone)
        if start_ms is None or end_ms is None or start_ms >= end_ms:
            raise ValueError("Timeline requires a nonempty bounded interval")
        legacy_segments, legacy_frames = self.legacy_timeline(start_ms, end_ms)
        rows = self._rows(start_ms=start_ms, end_ms=end_ms, columns=FRAME_COLUMNS)
        segments = []
        frames = [_frame(row) for row in rows]
        for row in rows:
            if row["id"] in legacy_frames:
                continue
            state = "foreground" if row["app_name"] else "unknown"
            end = max(row["start_ms"], min(row["end_ms"], end_ms))
            previous = segments[-1] if segments else None
            if (previous and previous.end_ms >= row["start_ms"] and
                    (previous.app_name, previous.window_title) == (row["app_name"], row["window_title"])):
                segments[-1] = Segment(previous.id, previous.start_ms, max(previous.end_ms, end),
                                       previous.app_name, previous.window_title, previous.state)
            else:
                segments.append(Segment(str(row["id"]), row["start_ms"], end, row["app_name"], row["window_title"], state))
        segments.extend(legacy_segments)
        segments.sort(key=lambda segment: (segment.start_ms, segment.id))
        return segments, frames

    def timeline(self, *, date=None, timezone="UTC", start_ms=None, end_ms=None,
                 app_name=None, cursor=None, limit=50) -> Page[Segment]:
        if date is not None:
            if start_ms is not None or end_ms is not None:
                raise ValueError("Specify either a date or UTC bounds")
            start_ms, end_ms = day_bounds(date, timezone)
        if start_ms is None or end_ms is None or start_ms >= end_ms:
            raise ValueError("Timeline requires a nonempty bounded interval")
        fingerprint, after = _cursor_key(cursor, ("timeline", start_ms, end_ms, app_name), limit, identifier_type=str)
        segments = []
        legacy_segments, legacy_frames = self.legacy_timeline(start_ms, end_ms)
        for row in self._rows(start_ms=start_ms, end_ms=end_ms, columns=SEGMENT_COLUMNS):
            if row["id"] in legacy_frames:
                continue
            state = "foreground" if row["app_name"] else "unknown"
            end = max(row["start_ms"], min(row["end_ms"], end_ms))
            previous = segments[-1] if segments else None
            if (previous and previous.end_ms >= row["start_ms"] and
                    (previous.app_name, previous.window_title) == (row["app_name"], row["window_title"])):
                segments[-1] = Segment(previous.id, previous.start_ms, max(previous.end_ms, end),
                                       previous.app_name, previous.window_title, previous.state)
            else:
                segments.append(Segment(str(row["id"]), row["start_ms"], end, row["app_name"], row["window_title"], state))
        segments.extend(legacy_segments)
        segments.sort(key=lambda segment: (segment.start_ms, segment.id))
        visible = [segment for segment in segments if (app_name is None or segment.app_name == app_name)
                   and (after is None or (segment.start_ms, segment.id) > after)]
        next_cursor = None
        if len(visible) > limit:
            last = visible[limit - 1]
            next_cursor = f"{fingerprint}.{last.start_ms}.{last.id}"
        return Page(visible[:limit], next_cursor)
