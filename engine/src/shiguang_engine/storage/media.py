from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from io import BytesIO
import os
from pathlib import Path, PureWindowsPath
from tempfile import NamedTemporaryFile
from threading import RLock
from uuid import uuid4

from PIL import Image

from .crypto import MediaAuthenticationError, MediaCrypto


@dataclass(frozen=True)
class SavedMedia:
    relative: str
    bytes: int
    key_id: str | None


def safe_path(root: Path, relative: str) -> Path:
    windows = PureWindowsPath(relative)
    if not windows.parts or windows.anchor or any(
        part == ".." or ":" in part or part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved()
        for part in windows.parts
    ):
        raise ValueError(f"Invalid relative path: {relative!r}")
    root = root.resolve()
    path = root.joinpath(*windows.parts).resolve()
    if not path.is_relative_to(root) or path == root:
        raise ValueError(f"Path escapes data directory: {relative!r}")
    return path


def encode_jpeg(image: Image.Image) -> bytes:
    output = BytesIO()
    (image if image.mode == "RGB" else image.convert("RGB")).save(output, "JPEG", quality=82)
    return output.getvalue()


def _atomic_write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(
            dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as output:
            temporary = Path(output.name)
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class Media:
    def __init__(self, root: Path, *, crypto: MediaCrypto | None = None,
                 original_cache_bytes: int = 16 * 1024 * 1024,
                 original_cache_items: int = 12,
                 thumbnail_cache_bytes: int = 8 * 1024 * 1024,
                 thumbnail_cache_items: int = 128):
        if min(original_cache_bytes, original_cache_items,
               thumbnail_cache_bytes, thumbnail_cache_items) <= 0:
            raise ValueError("Media cache limits must be positive")
        self.root = root.resolve()
        self.crypto = crypto if crypto is not None else MediaCrypto(self.root)
        self.original_cache_bytes = original_cache_bytes
        self.original_cache_items = original_cache_items
        self.thumbnail_cache_bytes = thumbnail_cache_bytes
        self.thumbnail_cache_items = thumbnail_cache_items
        self._cache_lock = RLock()
        self._original_cache: OrderedDict[str, tuple[str, bytes]] = OrderedDict()
        self._original_bytes = 0
        self._thumbnail_cache: OrderedDict[tuple[str, tuple[int, int]], bytes] = OrderedDict()
        self._thumbnail_bytes = 0
        self._cache_key_id = None
        self._cache_epoch = 0

    def _clear_cache_locked(self):
        self._original_cache.clear()
        self._original_bytes = 0
        self._thumbnail_cache.clear()
        self._thumbnail_bytes = 0
        self._cache_key_id = None
        self._cache_epoch += 1

    def clear_cache(self) -> int:
        with self._cache_lock:
            count = len(self._original_cache) + len(self._thumbnail_cache)
            self._clear_cache_locked()
            return count

    def invalidate(self, relative: str) -> None:
        with self._cache_lock:
            self._cache_epoch += 1
            cached = self._original_cache.pop(relative, None)
            if cached is not None:
                self._original_bytes -= len(cached[1])
            for key in [key for key in self._thumbnail_cache if key[0] == relative]:
                self._thumbnail_bytes -= len(self._thumbnail_cache[key])
                del self._thumbnail_cache[key]

    def cache_stats(self) -> dict:
        with self._cache_lock:
            return {
                "originals": len(self._original_cache),
                "original_bytes": self._original_bytes,
                "thumbnails": len(self._thumbnail_cache),
                "thumbnail_bytes": self._thumbnail_bytes,
            }

    def _cached_original(self, relative: str):
        with self._cache_lock:
            cached = self._original_cache.get(relative)
            if cached is None:
                return None
            self._original_cache.move_to_end(relative)
            return cached

    def _cache_original(self, relative: str, mime: str, body: bytes, epoch: int) -> None:
        size = len(body)
        if size > self.original_cache_bytes:
            return
        with self._cache_lock:
            if epoch != self._cache_epoch:
                return
            previous = self._original_cache.pop(relative, None)
            if previous is not None:
                self._original_bytes -= len(previous[1])
            self._original_cache[relative] = (mime, body)
            self._original_bytes += size
            while (len(self._original_cache) > self.original_cache_items
                   or self._original_bytes > self.original_cache_bytes):
                _old_key, (_old_mime, old_body) = self._original_cache.popitem(last=False)
                self._original_bytes -= len(old_body)

    def _cached_thumbnail(self, key):
        with self._cache_lock:
            cached = self._thumbnail_cache.get(key)
            if cached is not None:
                self._thumbnail_cache.move_to_end(key)
            return cached

    def _cache_thumbnail(self, key, body: bytes, epoch: int) -> None:
        size = len(body)
        if size > self.thumbnail_cache_bytes:
            return
        with self._cache_lock:
            if epoch != self._cache_epoch:
                return
            previous = self._thumbnail_cache.pop(key, None)
            if previous is not None:
                self._thumbnail_bytes -= len(previous)
            self._thumbnail_cache[key] = body
            self._thumbnail_bytes += size
            while (len(self._thumbnail_cache) > self.thumbnail_cache_items
                   or self._thumbnail_bytes > self.thumbnail_cache_bytes):
                _old_key, old_body = self._thumbnail_cache.popitem(last=False)
                self._thumbnail_bytes -= len(old_body)

    def save(self, image: Image.Image, at_ms: int) -> SavedMedia:
        at = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=at_ms)
        relative = f"frames/{at:%Y/%m/%d}/{uuid4()}.sgimg"
        plaintext = encode_jpeg(image)
        encrypted = self.crypto.encrypt(plaintext, "image/jpeg")
        _atomic_write(safe_path(self.root, relative), encrypted)
        return SavedMedia(relative, len(encrypted), self.crypto.key_id)

    def frame(self, image: Image.Image, at_ms: int) -> str:
        return self.save(image, at_ms).relative

    def original(self, relative: str) -> tuple[str, bytes]:
        source = safe_path(self.root, relative)
        encrypted = source.suffix.lower() == ".sgimg"
        if encrypted:
            key_id = self.crypto.key_id
            with self._cache_lock:
                if key_id != self._cache_key_id:
                    self._clear_cache_locked()
                    self._cache_key_id = key_id
        if not source.is_file():
            self.invalidate(relative)
            raise FileNotFoundError
        cached = self._cached_original(relative)
        if cached is not None:
            return cached
        with self._cache_lock:
            epoch = self._cache_epoch
        if encrypted:
            mime, body = self.crypto.decrypt(source.read_bytes())
            signatures = {
                "image/jpeg": b"\xff\xd8\xff",
                "image/png": b"\x89PNG\r\n\x1a\n",
                "image/webp": b"RIFF",
            }
            signature = signatures.get(mime)
            if signature is None or not body.startswith(signature):
                raise MediaAuthenticationError("Decrypted media is not a valid image")
            if mime == "image/webp" and body[8:12] != b"WEBP":
                raise MediaAuthenticationError("Decrypted media is not a valid image")
        else:
            formats = {
                ".jpg": ("image/jpeg", b"\xff\xd8\xff"),
                ".jpeg": ("image/jpeg", b"\xff\xd8\xff"),
                ".png": ("image/png", b"\x89PNG\r\n\x1a\n"),
            }
            expected = formats.get(source.suffix.lower())
            if expected is None:
                raise FileNotFoundError
            mime, signature = expected
            with source.open("rb") as stream:
                prefix = stream.read(len(signature))
                if prefix != signature:
                    raise FileNotFoundError
                body = prefix + stream.read()
        self._cache_original(relative, mime, body, epoch)
        return mime, body

    def read(self, relative: str) -> tuple[str, bytes]:
        return self.original(relative)

    def thumbnail(self, relative: str, size: tuple[int, int] = (320, 180)) -> tuple[str, bytes]:
        if len(size) != 2 or min(size) <= 0:
            raise ValueError("Thumbnail dimensions must be positive")
        key = (relative, (int(size[0]), int(size[1])))
        cached = self._cached_thumbnail(key)
        if cached is not None:
            return "image/jpeg", cached
        with self._cache_lock:
            epoch = self._cache_epoch
        _mime, body = self.original(relative)
        with Image.open(BytesIO(body)) as image:
            if image.format == "JPEG":
                try:
                    image.draft("RGB", size)
                except (OSError, ValueError):
                    pass
            image.thumbnail(size, Image.Resampling.BILINEAR)
            thumbnail = encode_jpeg(image)
        self._cache_thumbnail(key, thumbnail, epoch)
        return "image/jpeg", thumbnail

    def clear_thumbnails(self) -> int:
        self.clear_cache()
        directory = self.root / "thumbnails"
        if not directory.exists():
            return 0
        if directory.is_symlink() or directory.resolve() != directory:
            raise ValueError("Thumbnail directory is redirected")
        files = list(directory.glob("*.jpg"))
        for path in files:
            path.unlink(missing_ok=True)
        return len(files)
