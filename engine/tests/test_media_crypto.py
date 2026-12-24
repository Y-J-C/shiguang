from io import BytesIO
import os

import pytest
from PIL import Image

from shiguang_engine.storage.crypto import (
    CNGAESGCM, DPAPIMediaProtector, MEDIA_KEY_MAGIC, MediaAuthenticationError,
    MediaCrypto, MediaKeyUnavailable,
)


pytestmark = pytest.mark.skipif(os.name != "nt", reason="Requires Windows CNG and DPAPI")


def _jpeg_plaintext():
    output = BytesIO()
    Image.new("RGB", (24, 16), "navy").save(output, "JPEG", quality=85)
    return output.getvalue()


def test_windows_cng_aes256_gcm_roundtrip_nonce_uniqueness_and_tamper_detection():
    cipher = CNGAESGCM()
    key = bytes(range(32))
    first_nonce = bytes(range(12))
    second_nonce = bytes(range(12, 24))
    plaintext = b"synthetic frame payload for windows cng"
    header = b"SGIMG1-synthetic-header"

    first, first_tag = cipher.encrypt(key, first_nonce, plaintext, header)
    second, second_tag = cipher.encrypt(key, second_nonce, plaintext, header)
    assert first != second and first_tag != second_tag
    assert cipher.decrypt(key, first_nonce, first, first_tag, header) == plaintext
    assert cipher.decrypt(key, second_nonce, second, second_tag, header) == plaintext

    with pytest.raises(MediaAuthenticationError):
        cipher.decrypt(key, first_nonce, b"\x00" + first[1:], first_tag, header)
    with pytest.raises(MediaAuthenticationError):
        cipher.decrypt(key, first_nonce, first, first_tag[:-1] + bytes([first_tag[-1] ^ 1]), header)
    with pytest.raises(MediaAuthenticationError):
        cipher.decrypt(key, first_nonce, first, first_tag, header + b"tampered")
    with pytest.raises(MediaAuthenticationError):
        cipher.decrypt(bytes(32), first_nonce, first, first_tag, header)


def test_dpapi_media_key_persistence_and_sgimg_header_authentication(tmp_path):
    protector = DPAPIMediaProtector()
    protected = protector.protect(b"synthetic-current-user-key-material")
    assert protected != b"synthetic-current-user-key-material"
    assert protector.unprotect(protected) == b"synthetic-current-user-key-material"

    root = tmp_path / "data"
    crypto = MediaCrypto(root)
    jpeg = _jpeg_plaintext()
    first = crypto.encrypt(jpeg, "image/jpeg")
    second = crypto.encrypt(jpeg, "image/jpeg")
    assert first.startswith(b"SGIMG1") and first != second
    assert first[23:35] != second[23:35]
    assert crypto.decrypt(first) == ("image/jpeg", jpeg)

    key, _key_id = crypto._ensure_key(create=False)
    key_file = crypto.key_path.read_bytes()
    assert key_file.startswith(MEDIA_KEY_MAGIC)
    assert key not in key_file
    assert MediaCrypto(root).decrypt(first) == ("image/jpeg", jpeg)

    with pytest.raises(MediaAuthenticationError):
        crypto.decrypt(first[:-1] + bytes([first[-1] ^ 1]))
    tampered_nonce = bytearray(first)
    tampered_nonce[23] ^= 1
    with pytest.raises(MediaAuthenticationError):
        crypto.decrypt(bytes(tampered_nonce))


class _UnavailableProtector:
    def protect(self, _data):
        raise OSError("injected DPAPI unavailable")

    def unprotect(self, _data):
        raise OSError("injected DPAPI unavailable")


def test_media_key_unavailable_refuses_encryption(tmp_path):
    crypto = MediaCrypto(tmp_path, protector=_UnavailableProtector())
    assert crypto.available is False
    with pytest.raises(MediaKeyUnavailable):
        crypto.encrypt(_jpeg_plaintext())
    assert not crypto.key_path.exists()
