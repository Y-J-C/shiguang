"""Previewed record purges and verifiable full-data wipe transactions."""

from __future__ import annotations

from contextlib import closing, suppress
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
from time import time_ns
from uuid import uuid4
from zoneinfo import ZoneInfo

from .legacy_evidence import REPORT
from .legacy_v1 import JSONL_NAMES
from .media import safe_path

SCOPES = frozenset({"last_hour", "today", "all"})
HOUR_MS = 60 * 60 * 1000
MEDIA_EXTENSIONS = (".jpg", ".jpeg", ".png", ".sgimg")


def _now_ms():
    return time_ns() // 1_000_000


def _scope_error(scope):
    if scope not in SCOPES:
        raise ValueError("Invalid purge scope")


def _resolve_timezone(name):
    if name in (None, "", "local"):
        return datetime.now().astimezone().tzinfo, "local"
    if not isinstance(name, str) or len(name) > 128:
        raise ValueError("Invalid timezone")
    return ZoneInfo(name), name


def _bounds_for_scope(scope, cutoff_ms, zone):
    if scope == "last_hour":
        return cutoff_ms - HOUR_MS, cutoff_ms
    if scope == "today":
        current = datetime.fromtimestamp(cutoff_ms / 1000, zone)
        midnight = current.replace(hour=0, minute=0, second=0, microsecond=0)
        return int(midnight.timestamp() * 1000), cutoff_ms
    return None, None


def _observation_overlap_sql():
    return "start_ms < ? AND (end_ms > ? OR start_ms >= ?)", ()


def _files_under(directory: Path):
    if not directory.exists():
        return []
    if directory.is_symlink() or directory.resolve() != directory:
        raise ValueError("Managed directory is redirected")
    result = []
    for current, directories, names in os.walk(directory, followlinks=False):
        parent = Path(current)
        directories[:] = [
            name for name in directories if not (parent / name).is_symlink()
        ]
        for name in names:
            path = parent / name
            if path.is_file() or path.is_symlink():
                result.append(path)
    return sorted(result)


class MaintenanceManager:
    """Own preview, tombstone-free scoped deletion, and safe full wipe."""

    def __init__(
        self,
        storage,
        *,
        clock=_now_ms,
        service=None,
        vault=None,
        term_store=None,
        host=None,
    ):
        self.storage = storage
        self.clock = clock
        self.service = service
        self.vault = vault
        self.term_store = term_store
        self.host = host

    # ---------- host integration ----------

    def _host_method(self, name):
        method = getattr(self.host, name, None) if self.host is not None else None
        return method if callable(method) else None

    def _capture_quiesce(self, permanent):
        method = self._host_method("purge_stop_capture")
        if method is not None:
            result = method(permanent)
            return result if isinstance(result, dict) else {"ok": True, "snapshot": None}
        return {"ok": True, "snapshot": None}

    def _capture_restore(self, snapshot):
        method = self._host_method("purge_restore_capture")
        if method is not None and snapshot:
            method(snapshot)

    def _disable_mcp(self, permanent):
        method = self._host_method("purge_disable_mcp")
        if method is not None:
            result = method(permanent)
            return result if isinstance(result, dict) else {"ok": True}
        if self.service is not None:
            self.service.set_enabled(False)
        return {"ok": True}

    def _revoke_access(self):
        method = self._host_method("purge_revoke_access")
        if method is not None:
            return method()
        if self.service is not None and hasattr(self.service, "revoke_all_access"):
            return self.service.revoke_all_access()
        failures = 0
        revoked = 0
        accounts = {"default"}
        with closing(self.storage._connect(read=True)) as connection:
            rows = list(connection.execute("SELECT agent_id, status FROM agent_grants"))
        accounts.update(
            "default" if row["agent_id"] == "legacy-default" else f"agents/{row['agent_id']}"
            for row in rows
        )
        now = int(self.clock())
        with self.storage.write() as connection:
            for row in rows:
                if row["status"] == "active":
                    revoked += 1
                    connection.execute(
                        """UPDATE agent_grants
                           SET status='revoked', revoked_ms=?, updated_ms=?, revision=revision+1
                           WHERE agent_id=?""",
                        (now, now, row["agent_id"]),
                    )
        if self.vault is not None:
            for account in accounts:
                try:
                    self.vault.delete("Shiguang.MCP", account)
                except OSError:
                    failures += 1
        return {"revoked": revoked, "credential_failures": failures}

    def _clear_terms(self):
        method = self._host_method("purge_clear_terms")
        if method is not None:
            result = method()
            return result if isinstance(result, dict) else {"failures": 0}
        failures = 0
        try:
            if self.term_store is not None:
                self.term_store.clear()
            else:
                (self.storage.root / "privacy-keywords.bin").unlink(missing_ok=True)
            if self.storage.root.is_dir():
                for path in self.storage.root.glob(".privacy-keywords.bin.*.tmp"):
                    path.unlink(missing_ok=True)
        except OSError:
            failures += 1
        return {"failures": failures}

    def _invalidate_cursors(self):
        method = self._host_method("purge_invalidate_cursors")
        if method is not None:
            method()
            return
        if self.service is not None and hasattr(self.service, "invalidate_cursors"):
            self.service.invalidate_cursors()

    def _status(self):
        method = self._host_method("purge_status")
        if method is not None:
            result = method()
            return {
                "capture_enabled": bool(result.get("capture_enabled")),
                "mcp_enabled": bool(result.get("mcp_enabled")),
            }
        return {
            "capture_enabled": False,
            "mcp_enabled": bool(self.service is not None and self.service.enabled),
        }

    # ---------- database helpers ----------

    def _job(self, job_id):
        with closing(self.storage._connect(read=True)) as connection:
            row = connection.execute(
                "SELECT * FROM maintenance_jobs WHERE job_id=?", (job_id,)
            ).fetchone()
        return dict(row) if row is not None else None

    def _create_job(self, scope, *, timezone, cutoff_ms, start_ms, end_ms):
        job_id = uuid4().hex
        started = int(self.clock())
        with self.storage.write() as connection:
            connection.execute(
                """INSERT INTO maintenance_jobs(
                       job_id, kind, state, scope, timezone, cutoff_ms, start_ms, end_ms,
                       phase, started_ms
                   ) VALUES (?, 'purge', 'running', ?, ?, ?, ?, ?, 'started', ?)""",
                (job_id, scope, timezone, cutoff_ms, start_ms, end_ms, started),
            )
        return self._job(job_id)

    def _update_job(self, job_id, **fields):
        if not fields:
            return
        assignments = ", ".join(f"{key}=?" for key in fields)
        try:
            with self.storage.write() as connection:
                connection.execute(
                    f"UPDATE maintenance_jobs SET {assignments} WHERE job_id=?",
                    (*fields.values(), job_id),
                )
        except (sqlite3.Error, OSError):
            pass

    def _finish_job(self, job_id, state, *, error_code=None, result=None):
        self._update_job(
            job_id,
            state=state,
            phase="verified" if state == "completed" else "partial",
            finished_ms=int(self.clock()),
            error_code=error_code,
            result_json=json.dumps(result, ensure_ascii=False, separators=(",", ":"))
            if result is not None else None,
        )

    def _count_agents(self, *, active=True):
        query = "SELECT count(*) FROM agent_grants"
        if active:
            query += " WHERE status='active'"
        with closing(self.storage._connect(read=True)) as connection:
            return connection.execute(query).fetchone()[0]

    def _count_audit(self):
        with closing(self.storage._connect(read=True)) as connection:
            return connection.execute("SELECT count(*) FROM access_audit").fetchone()[0]

    def _count_observations(self):
        with closing(self.storage._connect(read=True)) as connection:
            return connection.execute("SELECT count(*) FROM observations").fetchone()[0]

    # ---------- file helpers ----------

    def _media_files(self):
        return _files_under(self.storage.root / "frames")

    def _thumbnail_files(self):
        return _files_under(self.storage.root / "thumbnails")

    def _legacy_files(self):
        files = {}
        root = self.storage.root
        report = root / REPORT
        if report.is_file():
            files[report] = None
            try:
                payload = json.loads(report.read_text(encoding="utf-8"))
                for relative in payload.get("files", {}):
                    if not isinstance(relative, str):
                        continue
                    try:
                        path = safe_path(root, relative)
                    except (ValueError, OSError):
                        continue
                    if path.is_file():
                        files[path] = None
            except (OSError, ValueError, RecursionError, AttributeError):
                pass
        if root.is_dir():
            for current, directories, names in os.walk(root, followlinks=False):
                parent = Path(current)
                directories[:] = [
                    name for name in directories
                    if not (parent / name).is_symlink()
                    and parent / name not in {root / "frames", root / "thumbnails"}
                ]
                for name in names:
                    path = parent / name
                    relative_parts = {part.lower() for part in path.relative_to(root).parts}
                    if name in JSONL_NAMES or (
                        "images" in relative_parts and path.suffix.lower() in MEDIA_EXTENSIONS
                    ):
                        files[path] = None
        return sorted(files)

    def _personal_term_files(self):
        root = self.storage.root
        paths = {root / "privacy-keywords.bin"}
        if self.term_store is not None:
            paths.add(Path(self.term_store.path))
        if root.is_dir():
            paths.update(root.glob(".privacy-keywords.bin.*.tmp"))
        return [path for path in sorted(paths) if path.exists()]

    @staticmethod
    def _relative(root, path):
        try:
            return path.relative_to(root).as_posix()
        except ValueError:
            return path.name

    def _delete_paths(self, paths):
        deleted = 0
        freed = 0
        pending = []
        root = self.storage.root
        for path in sorted(set(Path(item) for item in paths)):
            try:
                if not (path.is_file() or path.is_symlink()):
                    continue
                size = path.stat().st_size if path.is_file() else 0
                path.unlink(missing_ok=True)
            except FileNotFoundError:
                continue
            except OSError:
                pending.append(self._relative(root, path))
                continue
            deleted += 1
            freed += max(0, size)
        return deleted, freed, pending

    @staticmethod
    def _remove_empty_directories(directory):
        if not directory.is_dir() or directory.is_symlink():
            return
        for current, _directories, _names in os.walk(directory, topdown=False):
            with suppress(OSError):
                os.rmdir(current)

    # ---------- preview ----------

    def _scope_plan(self, start_ms, end_ms):
        clause, _ = _observation_overlap_sql()
        parameters = (end_ms, start_ms, start_ms)
        with closing(self.storage._connect(read=True)) as connection:
            rows = connection.execute(
                f"SELECT id, image, start_ms, end_ms, app_name, window_title, ui_text, text "
                f"FROM observations WHERE {clause}",
                parameters,
            ).fetchall()
            identifiers = [row["id"] for row in rows]
            searchable = sum(
                1 for row in rows
                if any((row[key] or "").strip() for key in ("app_name", "window_title", "ui_text", "text"))
            )
            boundary = sum(
                1 for row in rows
                if row["start_ms"] < start_ms or row["end_ms"] > end_ms
            )
            events = connection.execute(
                "SELECT count(*) FROM events WHERE at_ms >= ? AND at_ms < ?",
                (start_ms, end_ms),
            ).fetchone()[0]
            media_relatives = set()
            for row in rows:
                if row["image"]:
                    media_relatives.add(row["image"])
            media_relatives.update(
                row["relative_path"]
                for row in connection.execute(
                    "SELECT relative_path FROM media_assets "
                    "WHERE (created_ms >= ? AND created_ms < ?) "
                    "OR observation_id IN (SELECT id FROM observations WHERE " + clause + ")",
                    (start_ms, end_ms, end_ms, start_ms, start_ms),
                )
            )
        media_paths = []
        for relative in media_relatives:
            try:
                path = safe_path(self.storage.root, relative)
            except (ValueError, OSError):
                continue
            if path.is_file():
                media_paths.append(path)
        return {
            "identifiers": identifiers,
            "observations": len(rows),
            "searchable_records": searchable,
            "boundary_records": boundary,
            "events": events,
            "media_paths": media_paths,
            "media_relatives": media_relatives,
        }

    def preview(self, scope, *, timezone=None, now_ms=None):
        _scope_error(scope)
        cutoff = int(self.clock() if now_ms is None else now_ms)
        zone, timezone_name = _resolve_timezone(timezone)
        start_ms, end_ms = _bounds_for_scope(scope, cutoff, zone)
        status = self._status()
        if scope == "all":
            observations = self._count_observations()
            searchable = self._searchable_count()
            events = self._event_count()
            media_paths = self._media_files()
            thumbnail_paths = self._thumbnail_files()
            legacy_paths = self._legacy_files()
            term_paths = self._personal_term_files()
            active_agents = self._count_agents(active=True)
            bytes_total = sum(
                path.stat().st_size
                for path in [*media_paths, *thumbnail_paths, *legacy_paths, *term_paths]
                if path.is_file()
            )
            authorization_impact = (
                "将同时吊销所有 AI 助手授权并停止记录；已发给助手的外部内容无法追回。"
            )
            revoked_agents = active_agents
            retained_agents = 0
            boundary = 0
            media_count = len(media_paths)
        else:
            plan = self._scope_plan(start_ms, end_ms)
            observations = plan["observations"]
            searchable = plan["searchable_records"]
            events = plan["events"]
            media_paths = plan["media_paths"]
            thumbnail_paths = self._thumbnail_files()
            active_agents = self._count_agents(active=True)
            bytes_total = sum(
                path.stat().st_size
                for path in [*media_paths, *thumbnail_paths]
                if path.is_file()
            )
            authorization_impact = "保留所有 AI 助手授权和更早记录。"
            revoked_agents = 0
            retained_agents = active_agents
            boundary = plan["boundary_records"]
            media_count = len(media_paths)
        return {
            "scope": scope,
            "timezone": timezone_name,
            "cutoff_ms": cutoff,
            "start_ms": start_ms,
            "end_ms": end_ms,
            "observations": observations,
            "records": observations,
            "events": events,
            "searchable_records": searchable,
            "media_files": media_count,
            "estimated_media_files": media_count,
            "thumbnail_files": len(thumbnail_paths),
            "estimated_bytes": bytes_total,
            "bytes": bytes_total,
            "active_agents": active_agents,
            "revoked_agents": revoked_agents,
            "retained_agents": retained_agents,
            "boundary_records": boundary,
            "capture_enabled": status["capture_enabled"],
            "mcp_enabled": status["mcp_enabled"],
            "authorization_impact": authorization_impact,
            "authorization_summary": authorization_impact,
        }

    def _searchable_count(self):
        with closing(self.storage._connect(read=True)) as connection:
            return connection.execute(
                """SELECT count(*) FROM observations
                   WHERE trim(COALESCE(app_name, '')) <> '' OR trim(COALESCE(window_title, '')) <> ''
                      OR trim(COALESCE(ui_text, '')) <> '' OR trim(COALESCE(text, '')) <> ''"""
            ).fetchone()[0]

    def _event_count(self):
        with closing(self.storage._connect(read=True)) as connection:
            return connection.execute("SELECT count(*) FROM events").fetchone()[0]

    # ---------- purge execution ----------

    def purge(self, scope, *, timezone=None, cutoff_ms=None):
        _scope_error(scope)
        if cutoff_ms is not None and (type(cutoff_ms) is not int or cutoff_ms < 0):
            raise ValueError("Invalid purge cutoff")
        cutoff = int(self.clock() if cutoff_ms is None else cutoff_ms)
        zone, timezone_name = _resolve_timezone(timezone)
        start_ms, end_ms = _bounds_for_scope(scope, cutoff, zone)
        job = self._create_job(
            scope, timezone=timezone_name, cutoff_ms=cutoff, start_ms=start_ms, end_ms=end_ms,
        )
        return self._run_job(job)

    def _run_job(self, job):
        if (job.get("scope") or "all") == "all":
            return self._run_all(job)
        return self._run_scope(job)

    def _run_scope(self, job):
        job_id = job["job_id"]
        scope = job["scope"]
        cutoff = int(job["cutoff_ms"])
        zone, _ = _resolve_timezone(job.get("timezone"))
        start_ms, end_ms = (
            (job.get("start_ms"), job.get("end_ms"))
            if job.get("start_ms") is not None and job.get("end_ms") is not None
            else _bounds_for_scope(scope, cutoff, zone)
        )
        capture = self._capture_quiesce(False)
        if not capture.get("ok", True):
            verification = self._scoped_result(
                job, 0, 0, 0, 0, 0, [], status="partial", error_code="capture_not_stopped",
            )
            self._finish_job(job_id, "partial", error_code="capture_not_stopped", result=verification)
            return verification
        pending = []
        deleted_observations = 0
        deleted_events = 0
        deleted_media = 0
        deleted_thumbnails = 0
        bytes_freed = 0
        error_code = None
        try:
            with self.storage._writer, self.storage.maintenance():
                plan = self._scope_plan(start_ms, end_ms)
                deleted_observations = plan["observations"]
                identifiers = plan["identifiers"]
                media_relatives = set(plan["media_relatives"])
                with self.storage.write() as connection:
                    connection.execute("PRAGMA secure_delete=ON")
                    if identifiers:
                        placeholders = ", ".join("?" for _ in identifiers)
                        connection.execute(
                            f"DELETE FROM media_assets WHERE observation_id IN ({placeholders})",
                            identifiers,
                        )
                        connection.execute(
                            f"DELETE FROM observations WHERE id IN ({placeholders})",
                            identifiers,
                        )
                    connection.execute(
                        "DELETE FROM media_assets WHERE created_ms >= ? AND created_ms < ?",
                        (start_ms, end_ms),
                    )
                    deleted_events = connection.execute(
                        "DELETE FROM events WHERE at_ms >= ? AND at_ms < ?",
                        (start_ms, end_ms),
                    ).rowcount
                    connection.execute(
                        "INSERT INTO observations_fts(observations_fts) VALUES ('optimize')"
                    )
                with closing(self.storage._connect()) as connection:
                    with suppress(sqlite3.Error):
                        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                media_paths = []
                for relative in media_relatives:
                    try:
                        path = safe_path(self.storage.root, relative)
                    except (ValueError, OSError):
                        continue
                    media_paths.append(path)
                deleted_media, freed_media, media_pending = self._delete_paths(media_paths)
                thumbnails = self._thumbnail_files()
                deleted_thumbnails, freed_thumbnails, thumb_pending = self._delete_paths(thumbnails)
                self.storage.media.clear_cache()
                pending.extend(media_pending + thumb_pending)
                bytes_freed = freed_media + freed_thumbnails
                self._remove_empty_directories(self.storage.root / "frames")
                self._remove_empty_directories(self.storage.root / "thumbnails")
        except Exception:
            error_code = "purge_failed"
        finally:
            try:
                self._capture_restore(capture.get("snapshot"))
            except Exception:
                if error_code is None:
                    error_code = "capture_restart_failed"
        status = "completed" if not pending and error_code is None else "partial"
        result = self._scoped_result(
            job, deleted_observations, deleted_events, deleted_media,
            deleted_thumbnails, bytes_freed, pending,
            status=status, error_code=error_code,
        )
        self._finish_job(job_id, status, error_code=error_code, result=result)
        return result

    def _scoped_result(
        self, job, observations, events, media, thumbnails, bytes_freed, pending,
        *, status, error_code=None,
    ):
        active_agents = self._count_agents(active=True)
        return {
            "job_id": job["job_id"],
            "scope": job["scope"],
            "status": status,
            "partial": status != "completed",
            "timezone": job.get("timezone"),
            "cutoff_ms": job.get("cutoff_ms"),
            "start_ms": job.get("start_ms"),
            "end_ms": job.get("end_ms"),
            "observations_deleted": observations,
            "events_deleted": events,
            "media_files_deleted": media,
            "thumbnail_files_deleted": thumbnails,
            "bytes_freed": bytes_freed,
            "deleted": {
                "observations": observations,
                "events": events,
                "media_files": media,
                "thumbnail_files": thumbnails,
            },
            "active_agents": active_agents,
            "pending_files": len(pending),
            "error_code": error_code,
            "authorization_impact": "保留所有 AI 助手授权和更早记录。",
        }

    def _run_all(self, job):
        job_id = job["job_id"]
        failures = []
        deleted_observations = self._count_observations()
        deleted_audit = self._count_audit()
        self._update_job(job_id, phase="disabling")
        capture = self._capture_quiesce(True)
        if not capture.get("ok", True):
            failures.append("capture_not_stopped")
        if capture.get("persist_failed"):
            failures.append("capture_config_persist_failed")
        self._update_job(job_id, phase="disabling_mcp")
        mcp = self._disable_mcp(True)
        if not mcp.get("ok", True):
            failures.append(mcp.get("error_code") or "mcp_disable_failed")
        self._update_job(job_id, phase="revoking")
        try:
            access = self._revoke_access()
        except Exception:
            access = {"revoked": 0, "credential_failures": 1}
        credential_failures = int(access.get("credential_failures", 0))
        if credential_failures:
            failures.append("credential_cleanup_failed")
        self._invalidate_cursors()
        self._update_job(job_id, phase="clearing_privacy_terms")
        terms = self._clear_terms()
        pending_files = 0
        bytes_freed = 0
        if terms.get("failures", 0):
            failures.append("privacy_terms_cleanup_failed")
        if not capture.get("ok", True):
            verification = self._verify_all(
                credential_failures=credential_failures,
                pending_files=0,
                failures=failures,
            )
            result = self._all_result(job_id, verification, failures, 0, 0, 0, 0)
            self._finish_job(job_id, "partial", error_code=failures[0], result=result)
            return result
        blocking_failures = {
            "capture_config_persist_failed", "mcp_disable_failed", "credential_cleanup_failed",
        }
        if any(code in blocking_failures for code in failures):
            verification = self._verify_all(
                credential_failures=credential_failures,
                pending_files=0,
                failures=failures,
            )
            result = self._all_result(job_id, verification, failures, 0, 0, 0, 0)
            self._finish_job(job_id, "partial", error_code=failures[0], result=result)
            return result
        try:
            with self.storage._writer, self.storage.maintenance():
                self._update_job(job_id, phase="rebuilding")
                current_job = self._job(job_id) or job
                self.storage.rebuild_empty(preserve_maintenance_jobs=[current_job])
                self._update_job(job_id, phase="clearing_files")
                paths = [
                    *self._media_files(),
                    *self._thumbnail_files(),
                    *self._legacy_files(),
                    *self._personal_term_files(),
                ]
                _deleted, freed, pending = self._delete_paths(paths)
                self.storage.media.clear_cache()
                bytes_freed = freed
                pending_files = len(pending)
                if pending_files:
                    failures.append("file_cleanup_pending")
                self._remove_empty_directories(self.storage.root / "frames")
                self._remove_empty_directories(self.storage.root / "thumbnails")
        except Exception:
            failures.append("database_rebuild_failed")
        self._update_job(job_id, phase="verifying")
        verification = self._verify_all(
            credential_failures=credential_failures,
            pending_files=pending_files,
            failures=failures,
        )
        status = "completed" if verification["verified_empty"] else "partial"
        error_code = failures[0] if failures else (None if status == "completed" else "verification_failed")
        result = self._all_result(
            job_id, verification, failures, deleted_observations, deleted_audit,
            pending_files, bytes_freed,
        )
        self._finish_job(job_id, status, error_code=error_code, result=result)
        return result

    def _all_result(
        self, job_id, verification, failures, deleted_observations, deleted_audit,
        pending_files, bytes_freed,
    ):
        status = "completed" if verification["verified_empty"] else "partial"
        return {
            "job_id": job_id,
            "scope": "all",
            "status": status,
            "partial": status != "completed",
            **verification,
            "verification": dict(verification),
            "deleted": {
                "observations": deleted_observations,
                "audit_records": deleted_audit,
                "pending_files": pending_files,
            },
            "bytes_freed": bytes_freed,
            "credential_failures": verification.get("credential_failures", 0),
            "pending_files": pending_files,
            "failures": failures,
            "error_code": failures[0] if failures else (None if status == "completed" else "verification_failed"),
            "message": "全部数据已清空" if status == "completed" else "部分内容待清理",
        }

    def _verify_all(self, *, credential_failures, pending_files, failures):
        capture_mcp = self._status()
        observations = media_files = thumbnails = searchable = active_agents = audit = None
        fts_ok = False
        try:
            with closing(self.storage._connect(read=True)) as connection:
                observations = connection.execute("SELECT count(*) FROM observations").fetchone()[0]
                searchable = connection.execute(
                    """SELECT count(*) FROM observations
                       WHERE trim(COALESCE(app_name, '')) <> '' OR trim(COALESCE(window_title, '')) <> ''
                          OR trim(COALESCE(ui_text, '')) <> '' OR trim(COALESCE(text, '')) <> ''"""
                ).fetchone()[0]
                active_agents = connection.execute(
                    "SELECT count(*) FROM agent_grants WHERE status='active'"
                ).fetchone()[0]
                audit = connection.execute("SELECT count(*) FROM access_audit").fetchone()[0]
            with closing(self.storage._connect()) as connection:
                connection.execute(
                    "INSERT INTO observations_fts(observations_fts, rank) VALUES ('integrity-check', 1)"
                )
            fts_ok = True
        except (sqlite3.Error, OSError):
            fts_ok = False
        try:
            media_files = len(self._media_files())
            thumbnails = len(self._thumbnail_files())
        except (OSError, ValueError):
            media_files = media_files if media_files is not None else 1
            thumbnails = thumbnails if thumbnails is not None else 1
        term_exists = bool(self._personal_term_files())
        verified = (
            observations == 0
            and media_files == 0
            and thumbnails == 0
            and searchable == 0
            and active_agents == 0
            and audit == 0
            and not capture_mcp["capture_enabled"]
            and not capture_mcp["mcp_enabled"]
            and fts_ok
            and not term_exists
            and credential_failures == 0
            and pending_files == 0
            and not any(
                code for code in failures
                if code in {
                    "capture_not_stopped", "capture_config_persist_failed",
                    "mcp_disable_failed", "credential_cleanup_failed",
                    "privacy_terms_cleanup_failed", "database_rebuild_failed", "file_cleanup_pending",
                }
            )
        )
        return {
            "observations": observations if observations is not None else -1,
            "media_files": media_files if media_files is not None else -1,
            "thumbnail_files": thumbnails if thumbnails is not None else -1,
            "searchable_records": searchable if searchable is not None else -1,
            "active_agents": active_agents if active_agents is not None else -1,
            "audit_records": audit if audit is not None else -1,
            "capture_enabled": capture_mcp["capture_enabled"],
            "mcp_enabled": capture_mcp["mcp_enabled"],
            "credential_failures": credential_failures,
            "pending_files": pending_files,
            "privacy_terms_remaining": term_exists,
            "fts_verified": fts_ok,
            "verified_empty": bool(verified),
        }

    def recover_pending(self):
        with closing(self.storage._connect(read=True)) as connection:
            rows = [
                dict(row) for row in connection.execute(
                    "SELECT * FROM maintenance_jobs WHERE state='running' ORDER BY started_ms, job_id"
                )
            ]
        results = []
        for job in rows:
            if not job.get("scope"):
                job["scope"] = job["kind"] if job.get("kind") in SCOPES else "all"
            try:
                results.append(self._run_job(job))
            except Exception:
                self._finish_job(job["job_id"], "partial", error_code="recovery_failed")
                results.append({
                    "job_id": job["job_id"],
                    "scope": job.get("scope"),
                    "status": "partial",
                    "partial": True,
                    "verified_empty": False,
                    "error_code": "recovery_failed",
                })
        return results
