"""Rolling original-image retention and storage-usage accounting."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
from sqlite3 import Error as DatabaseError
from threading import Event, Lock, RLock, Thread
from time import time_ns

from ..mcp_config import StoragePolicy
from .media import safe_path


MEDIA_SUFFIXES = {".jpg", ".jpeg", ".png", ".sgimg"}
MEDIA_EXTENSIONS = ("*.jpg", "*.jpeg", "*.png", "*.sgimg")
DAY_MS = 24 * 60 * 60 * 1000


def _now_ms() -> int:
    return time_ns() // 1_000_000


class RetentionManager:
    """Expire old originals and trim excess by oldest media without touching text."""

    def __init__(
        self,
        storage,
        *,
        policy=None,
        clock=_now_ms,
        interval=1800,
        write_check_count=16,
        write_check_bytes=32 * 1024 * 1024,
        audit_retention_days=90,
    ):
        if (
            interval <= 0 or write_check_count <= 0 or write_check_bytes <= 0
            or audit_retention_days <= 0
        ):
            raise ValueError("Retention budgets must be positive")
        self.storage = storage
        self._policy = policy
        self.clock = clock
        self.interval = float(interval)
        self.write_check_count = int(write_check_count)
        self.write_check_bytes = int(write_check_bytes)
        self.audit_retention_days = int(audit_retention_days)
        self._lock = RLock()
        self._pending_lock = Lock()
        self._scanned = False
        self._expired_leftovers_cleaned = False
        self._verified_once = False
        self._pending_count = 0
        self._pending_bytes = 0
        self._stop = Event()
        self._wakeup = Event()
        self._thread: Thread | None = None

    def _current_policy(self):
        value = self._policy() if callable(self._policy) else self._policy
        return value if value is not None else StoragePolicy()

    def _frame_files(self) -> list[Path]:
        frames = self.storage.root / "frames"
        if not frames.is_dir():
            return []
        return [
            path for pattern in MEDIA_EXTENSIONS
            for path in frames.glob(f"*/*/*/{pattern}")
            if path.is_file()
        ]

    @staticmethod
    def _key_id_from_path(path: Path) -> str | None:
        try:
            with path.open("rb") as stream:
                prefix = stream.read(64)
        except OSError:
            return None
        if len(prefix) < 23 or not prefix.startswith(b"SGIMG1"):
            return None
        try:
            value = prefix[7:23].decode("ascii")
        except UnicodeDecodeError:
            return None
        return value if len(value) == 16 else None

    def scan_legacy(self, *, force: bool = False) -> int:
        with self._lock:
            if self._scanned and not force:
                return 0
            rows = []
            existing = {}
            with closing(self.storage._connect(read=True)) as connection:
                for row in connection.execute(
                    "SELECT relative_path, observation_id, key_id, state FROM media_assets"
                ):
                    existing[row["relative_path"]] = (
                        row["observation_id"], row["key_id"], row["state"]
                    )
                for row in connection.execute(
                    "SELECT id, image, start_ms FROM observations WHERE image IS NOT NULL"
                ):
                    rows.append((row["id"], row["image"], row["start_ms"]))
            candidates = {}
            for identifier, relative, started in rows:
                tracked = existing.get(relative)
                if tracked is not None:
                    tracked_obs, tracked_key, tracked_state = tracked
                    needs_key = relative.lower().endswith(".sgimg") and tracked_key is None
                    if tracked_state == "expired" or (tracked_obs is not None and not needs_key):
                        continue
                try:
                    path = safe_path(self.storage.root, relative)
                except (ValueError, OSError):
                    continue
                candidates[relative] = (identifier, started, path)
            for path in self._frame_files():
                relative = path.relative_to(self.storage.root).as_posix()
                if relative in candidates or relative in existing:
                    continue
                created_ms = path.stat().st_mtime_ns // 1_000_000
                candidates[relative] = (None, created_ms, path)
            inserted = 0
            items = list(candidates.items())
            for offset in range(0, len(items), 200):
                if self._stop.is_set():
                    return inserted
                batch = items[offset:offset + 200]
                with self.storage.write() as connection:
                    for relative, (identifier, created_ms, path) in batch:
                        try:
                            size = path.stat().st_size if path.is_file() else 0
                            key_id = (
                                self._key_id_from_path(path)
                                if relative.lower().endswith(".sgimg") else None
                            )
                        except OSError:
                            size = 0
                            key_id = None
                        cursor = connection.execute(
                            """INSERT OR IGNORE INTO media_assets(
                                   observation_id, relative_path, created_ms, bytes, key_id, state
                               ) VALUES (?, ?, ?, ?, ?, 'available')""",
                            (identifier, relative, created_ms, size, key_id),
                        )
                        inserted += cursor.rowcount
                        connection.execute(
                            """UPDATE media_assets
                               SET observation_id=COALESCE(?, observation_id),
                                   key_id=COALESCE(?, key_id)
                               WHERE relative_path=? AND state='available'""",
                            (identifier, key_id, relative),
                        )
            self._scanned = True
            return inserted

    def note_media_written(self, relative: str, bytes_count: int) -> None:
        with self._pending_lock:
            self._pending_count += 1
            self._pending_bytes += max(0, int(bytes_count))
            if (
                self._pending_count < self.write_check_count
                and self._pending_bytes < self.write_check_bytes
            ):
                return
            self._pending_count = 0
            self._pending_bytes = 0
            thread = self._thread
            background_running = thread is not None and thread.is_alive()
        if background_running:
            self._wakeup.set()
            return
        self.run()

    def _database_bytes(self) -> int:
        total = 0
        for suffix in ("", "-wal", "-shm"):
            path = Path(f"{self.storage.path}{suffix}")
            try:
                total += path.stat().st_size
            except OSError:
                pass
        return total

    def stats(self) -> dict:
        thread = self._thread
        background_running = thread is not None and thread.is_alive()
        if not self._scanned and not background_running:
            self.scan_legacy()
        summary = self.storage.media_asset_summary()
        available, originals_bytes = summary.get("available", (0, 0))
        expired, _ = summary.get("expired", (0, 0))
        policy = self._current_policy()
        database_bytes = self._database_bytes()
        max_bytes = policy.max_media_mb * 1024 * 1024
        return {
            "originals_bytes": originals_bytes,
            "database_bytes": database_bytes,
            "total_bytes": originals_bytes + database_bytes,
            "max_bytes": max_bytes,
            "image_retention_days": policy.image_retention_days,
            "max_media_mb": policy.max_media_mb,
            "available_originals": available,
            "expired_originals": expired,
            "encryption_available": bool(self.storage.media.crypto.available),
        }

    def _clear_expired_leftovers(self, assets) -> None:
        for asset in assets:
            if asset["state"] != "expired":
                continue
            try:
                path = safe_path(self.storage.root, asset["relative_path"])
                path.unlink(missing_ok=True)
            except (ValueError, OSError):
                pass

    def _asset_exists(self, asset) -> bool:
        try:
            return safe_path(self.storage.root, asset["relative_path"]).is_file()
        except (ValueError, OSError):
            return False

    def _expire(self, assets) -> tuple[int, int]:
        total_expired = 0
        freed = 0
        for offset in range(0, len(assets), 100):
            if self._stop.is_set():
                break
            chunk = assets[offset:offset + 100]
            expired = []
            for asset in chunk:
                try:
                    path = safe_path(self.storage.root, asset["relative_path"])
                    size = path.stat().st_size if path.is_file() else asset["bytes"]
                    path.unlink(missing_ok=True)
                except FileNotFoundError:
                    size = asset["bytes"]
                except (ValueError, OSError):
                    continue
                expired.append(asset)
                freed += max(0, size)
            if not expired:
                continue
            with self.storage.write() as connection:
                for asset in expired:
                    connection.execute(
                        "UPDATE media_assets SET state='expired' WHERE id=? AND state='available'",
                        (asset["id"],),
                    )
                    connection.execute(
                        """UPDATE observations
                           SET image=NULL, width=NULL, height=NULL, media_state='expired'
                           WHERE image=?""",
                        (asset["relative_path"],),
                    )
            total_expired += len(expired)
        if not total_expired:
            return 0, 0
        try:
            self.storage.media.clear_thumbnails()
        except (ValueError, OSError):
            pass
        return total_expired, freed

    def _expire_audit(self, now_ms: int) -> int:
        cutoff = now_ms - self.audit_retention_days * DAY_MS
        try:
            with self.storage.write() as connection:
                return connection.execute(
                    "DELETE FROM access_audit WHERE at_ms < ?", (cutoff,)
                ).rowcount
        except (DatabaseError, OSError):
            return 0

    def run(self, *, now_ms: int | None = None) -> dict:
        with self._lock:
            self.scan_legacy()
            now = self.clock() if now_ms is None else int(now_ms)
            policy = self._current_policy()
            if not self._expired_leftovers_cleaned:
                self._clear_expired_leftovers(self.storage.media_assets(states=("expired",)))
                self._expired_leftovers_cleaned = True
            thread = self._thread
            background_running = thread is not None and thread.is_alive()
            should_verify = (not self._verified_once) or (not background_running)
            if policy.image_retention_days == 0:
                expired = self.storage.media_assets(states=("available",))
            else:
                cutoff = now - policy.image_retention_days * DAY_MS
                if should_verify:
                    available = self.storage.media_assets(states=("available",))
                    expired = [
                        asset for asset in available
                        if asset["created_ms"] < cutoff or not self._asset_exists(asset)
                    ]
                    self._verified_once = True
                else:
                    expired = self.storage.media_assets(
                        states=("available",), created_before=cutoff,
                    )
            expired_count, freed = self._expire(expired)
            max_bytes = policy.max_media_mb * 1024 * 1024
            _, total_bytes = self.storage.media_asset_summary().get("available", (0, 0))
            if total_bytes > max_bytes:
                remaining = self.storage.media_assets(states=("available",))
                target = int(max_bytes * 0.9)
                excess = []
                for asset in remaining:
                    if total_bytes <= target:
                        break
                    excess.append(asset)
                    total_bytes -= asset["bytes"]
                count, bytes_freed = self._expire(excess)
                expired_count += count
                freed += bytes_freed
            expired_audit = self._expire_audit(now)
            return {
                "expired": expired_count,
                "bytes_freed": freed,
                "expired_audit": expired_audit,
            }

    def start_background(self, *, run_immediately: bool = False) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._wakeup.clear()
        self._thread = Thread(
            target=self._loop,
            kwargs={"run_immediately": run_immediately},
            name="shiguang-retention",
            daemon=True,
        )
        self._thread.start()

    def _loop(self, *, run_immediately: bool = False) -> None:
        if run_immediately and not self._stop.is_set():
            try:
                self.run()
            except Exception:
                pass
        while not self._stop.is_set():
            self._wakeup.wait(self.interval)
            self._wakeup.clear()
            if self._stop.is_set():
                break
            try:
                self.run()
            except Exception:
                pass

    def stop_background(self) -> None:
        self._stop.set()
        self._wakeup.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)
        self._thread = None
