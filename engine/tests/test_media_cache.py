from concurrent.futures import ThreadPoolExecutor
from io import BytesIO

import pytest
from PIL import Image

from shiguang_engine.storage.media import Media, encode_jpeg


class _CountingCrypto:
    available = True

    def __init__(self):
        self.key_id = "synthetic-key-a"
        self.blobs = {}
        self.encrypts = 0
        self.decrypts = 0

    def encrypt(self, body, mime):
        self.encrypts += 1
        token = f"synthetic-cipher-{self.encrypts}".encode()
        self.blobs[token] = (mime, body)
        return token

    def decrypt(self, blob):
        self.decrypts += 1
        return self.blobs[blob]


def _saved(media, color="navy", size=(320, 180)):
    image = Image.new("RGB", size, color)
    return media.save(image, 1)


def test_thumbnail_then_original_shares_decrypted_original_and_clear_invalidates(tmp_path):
    crypto = _CountingCrypto()
    media = Media(tmp_path, crypto=crypto)
    saved = _saved(media)

    mime, thumbnail = media.thumbnail(saved.relative, (120, 80))
    assert mime == "image/jpeg" and crypto.decrypts == 1
    with Image.open(BytesIO(thumbnail)) as image:
        assert image.size == (120, 68)

    original_mime, original = media.original(saved.relative)
    assert original_mime == "image/jpeg" and original.startswith(b"\xff\xd8\xff")
    assert crypto.decrypts == 1
    assert media.thumbnail(saved.relative, (120, 80))[1] == thumbnail
    assert crypto.decrypts == 1
    assert media.cache_stats()["originals"] == 1
    assert media.cache_stats()["thumbnails"] == 1

    media.clear_thumbnails()
    assert media.cache_stats() == {
        "originals": 0, "original_bytes": 0, "thumbnails": 0, "thumbnail_bytes": 0,
    }
    assert media.original(saved.relative)[1] == original
    assert crypto.decrypts == 2


def test_cache_bounds_evict_lru_and_deleted_files_never_return_cached_bytes(tmp_path):
    crypto = _CountingCrypto()
    body_size = max(
        len(encode_jpeg(Image.new("RGB", (64, 36), color)))
        for color in ("red", "green", "blue")
    )
    media = Media(
        tmp_path, crypto=crypto,
        original_cache_bytes=body_size * 2,
        original_cache_items=2,
        thumbnail_cache_bytes=32 * 1024,
        thumbnail_cache_items=2,
    )
    first = _saved(media, "red", size=(64, 36))
    second = _saved(media, "green", size=(64, 36))
    third = _saved(media, "blue", size=(64, 36))
    for saved in (first, second, third):
        media.original(saved.relative)
    stats = media.cache_stats()
    assert stats["originals"] == 2
    assert stats["original_bytes"] <= body_size * 2

    for saved in (first, second, third):
        media.thumbnail(saved.relative, (80, 45))
    stats = media.cache_stats()
    assert stats["thumbnails"] == 2
    assert stats["thumbnail_bytes"] <= 32 * 1024

    media.original(first.relative)
    (tmp_path / first.relative).unlink()
    with pytest.raises(FileNotFoundError):
        media.original(first.relative)
    with pytest.raises(FileNotFoundError):
        media.thumbnail(first.relative, (80, 45))


def test_key_change_invalidates_cached_plaintext_and_cache_is_thread_safe(tmp_path):
    crypto = _CountingCrypto()
    media = Media(tmp_path, crypto=crypto)
    saved = _saved(media)
    media.original(saved.relative)
    media.thumbnail(saved.relative, (80, 45))
    assert crypto.decrypts == 1

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(
            lambda _: (media.thumbnail(saved.relative, (80, 45))[1],
                       media.original(saved.relative)[1]),
            range(24),
        ))
    assert len(results) == 24 and crypto.decrypts == 1

    crypto.key_id = "synthetic-key-b"
    media.original(saved.relative)
    assert crypto.decrypts == 2
