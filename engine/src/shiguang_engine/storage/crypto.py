"""Windows-native authenticated encryption for local Shiguang media files."""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import re
import secrets
from tempfile import NamedTemporaryFile
from threading import RLock
from typing import Protocol


MEDIA_KEY_MAGIC = b"SGKEY1\x00"
MEDIA_MAGIC = b"SGIMG1"
MEDIA_VERSION = 1
MEDIA_NONCE_BYTES = 12
MEDIA_TAG_BYTES = 16
MEDIA_KEY_BYTES = 32
MEDIA_KEY_ID_BYTES = 16
KEY_ID_PATTERN = re.compile(r"^[0-9a-f]{16}$")


class MediaCryptoError(RuntimeError):
    """Base error for protected media operations."""


class MediaKeyUnavailable(MediaCryptoError):
    """Raised when the current-user media key cannot be protected or loaded."""


class MediaAuthenticationError(MediaCryptoError):
    """Raised when an encrypted media header or payload fails authentication."""


class MediaFormatError(MediaCryptoError):
    """Raised when an encrypted media file has an unsupported layout."""


class Protector(Protocol):
    def protect(self, data: bytes) -> bytes: ...

    def unprotect(self, data: bytes) -> bytes: ...


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


class DPAPIMediaProtector:
    """Protect media-key bytes with Windows DPAPI in the current user scope."""

    _ENTROPY = b"Shiguang.Media.Key.v1"
    _UI_FORBIDDEN = 0x01

    def __init__(self):
        if os.name != "nt" or not hasattr(ctypes, "WinDLL"):
            raise OSError("Windows DPAPI is unavailable")
        self._crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._protect = self._crypt32.CryptProtectData
        self._protect.argtypes = (
            ctypes.POINTER(_DataBlob), ctypes.c_wchar_p, ctypes.POINTER(_DataBlob),
            ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DataBlob),
        )
        self._protect.restype = wintypes.BOOL
        self._unprotect = self._crypt32.CryptUnprotectData
        self._unprotect.argtypes = (
            ctypes.POINTER(_DataBlob), ctypes.POINTER(ctypes.c_wchar_p), ctypes.POINTER(_DataBlob),
            ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DataBlob),
        )
        self._unprotect.restype = wintypes.BOOL
        self._free = self._kernel32.LocalFree
        self._free.argtypes = (ctypes.c_void_p,)
        self._free.restype = ctypes.c_void_p

    @staticmethod
    def _blob(data: bytes):
        buffer = ctypes.create_string_buffer(data, max(1, len(data)))
        return buffer, _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))

    def _call(self, function, data: bytes) -> bytes:
        buffer, source = self._blob(data)
        entropy_buffer, entropy = self._blob(self._ENTROPY)
        output = _DataBlob()
        ok = function(
            ctypes.byref(source),
            "Shiguang protected media key" if function is self._protect else None,
            ctypes.byref(entropy),
            None,
            None,
            self._UI_FORBIDDEN,
            ctypes.byref(output),
        )
        del buffer, entropy_buffer
        if not ok:
            raise OSError(f"Windows DPAPI call failed ({ctypes.get_last_error()})")
        try:
            return ctypes.string_at(output.pbData, output.cbData) if output.cbData else b""
        finally:
            self._free(output.pbData)

    def protect(self, data: bytes) -> bytes:
        return self._call(self._protect, data)

    def unprotect(self, data: bytes) -> bytes:
        return self._call(self._unprotect, data)


class _AuthenticatedCipherModeInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.ULONG),
        ("dwInfoVersion", wintypes.ULONG),
        ("pbNonce", ctypes.POINTER(ctypes.c_ubyte)),
        ("cbNonce", wintypes.ULONG),
        ("pbAuthData", ctypes.POINTER(ctypes.c_ubyte)),
        ("cbAuthData", wintypes.ULONG),
        ("pbTag", ctypes.POINTER(ctypes.c_ubyte)),
        ("cbTag", wintypes.ULONG),
        ("pbMacContext", ctypes.POINTER(ctypes.c_ubyte)),
        ("cbMacContext", wintypes.ULONG),
        ("cbAAD", wintypes.ULONG),
        ("cbData", ctypes.c_ulonglong),
        ("dwFlags", wintypes.ULONG),
    ]


def _byte_buffer(data: bytes, *, minimum: int = 1):
    return ctypes.create_string_buffer(data, max(minimum, len(data)))


def _pointer(buffer):
    return ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))


def _status_error(status: int) -> str:
    return f"0x{status & 0xFFFFFFFF:08X}"


class CNGAESGCM:
    """Standard AES-256-GCM via Windows CNG bcrypt.dll."""

    _BCRYPT_CHAINING_MODE = "ChainingMode"
    _BCRYPT_CHAIN_MODE_GCM = "ChainingModeGCM"
    _BCRYPT_OBJECT_LENGTH = "ObjectLength"
    _AUTH_MODE_VERSION = 1

    def __init__(self):
        if os.name != "nt":
            raise OSError("Windows CNG is unavailable")
        self._bcrypt = ctypes.WinDLL("bcrypt", use_last_error=True)
        self._open = self._bcrypt.BCryptOpenAlgorithmProvider
        self._open.argtypes = (
            ctypes.POINTER(ctypes.c_void_p), ctypes.c_wchar_p, ctypes.c_wchar_p, wintypes.ULONG,
        )
        self._open.restype = wintypes.LONG
        self._close = self._bcrypt.BCryptCloseAlgorithmProvider
        self._close.argtypes = (ctypes.c_void_p, wintypes.ULONG)
        self._close.restype = wintypes.LONG
        self._set = self._bcrypt.BCryptSetProperty
        self._set.argtypes = (
            ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_void_p, wintypes.ULONG, wintypes.ULONG,
        )
        self._set.restype = wintypes.LONG
        self._get = self._bcrypt.BCryptGetProperty
        self._get.argtypes = (
            ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_void_p, wintypes.ULONG,
            ctypes.POINTER(wintypes.ULONG), wintypes.ULONG,
        )
        self._get.restype = wintypes.LONG
        self._generate = self._bcrypt.BCryptGenerateSymmetricKey
        self._generate.argtypes = (
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, wintypes.ULONG,
            ctypes.c_void_p, wintypes.ULONG, wintypes.ULONG,
        )
        self._generate.restype = wintypes.LONG
        self._destroy = self._bcrypt.BCryptDestroyKey
        self._destroy.argtypes = (ctypes.c_void_p,)
        self._destroy.restype = wintypes.LONG
        self._encrypt = self._bcrypt.BCryptEncrypt
        self._encrypt.argtypes = self._crypt_argtypes()
        self._encrypt.restype = wintypes.LONG
        self._decrypt = self._bcrypt.BCryptDecrypt
        self._decrypt.argtypes = self._crypt_argtypes()
        self._decrypt.restype = wintypes.LONG

    @staticmethod
    def _crypt_argtypes():
        return (
            ctypes.c_void_p, ctypes.c_void_p, wintypes.ULONG, ctypes.c_void_p,
            ctypes.c_void_p, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG,
            ctypes.POINTER(wintypes.ULONG), wintypes.ULONG,
        )

    def _open_algorithm(self):
        algorithm = ctypes.c_void_p()
        status = self._open(ctypes.byref(algorithm), "AES", None, 0)
        if status != 0:
            raise MediaKeyUnavailable(f"Windows CNG AES initialization failed ({_status_error(status)})")
        mode = self._BCRYPT_CHAIN_MODE_GCM.encode("utf-16le") + b"\x00\x00"
        mode_buffer = _byte_buffer(mode)
        status = self._set(
            algorithm, self._BCRYPT_CHAINING_MODE, ctypes.cast(mode_buffer, ctypes.c_void_p), len(mode), 0,
        )
        if status != 0:
            self._close(algorithm, 0)
            raise MediaKeyUnavailable(f"Windows CNG GCM mode is unavailable ({_status_error(status)})")
        return algorithm

    def _key_handle(self, algorithm, key: bytes):
        if len(key) != MEDIA_KEY_BYTES:
            raise ValueError("AES-256 requires a 32-byte key")
        object_length = wintypes.ULONG()
        result = wintypes.ULONG()
        status = self._get(
            algorithm, self._BCRYPT_OBJECT_LENGTH, ctypes.byref(object_length),
            ctypes.sizeof(object_length), ctypes.byref(result), 0,
        )
        if status != 0 or object_length.value == 0:
            raise MediaKeyUnavailable(f"Windows CNG key sizing failed ({_status_error(status)})")
        key_object = ctypes.create_string_buffer(object_length.value)
        secret_buffer = _byte_buffer(key)
        handle = ctypes.c_void_p()
        status = self._generate(
            algorithm, ctypes.byref(handle), ctypes.cast(key_object, ctypes.c_void_p),
            object_length.value, ctypes.cast(secret_buffer, ctypes.c_void_p), len(key), 0,
        )
        if status != 0:
            raise MediaKeyUnavailable(f"Windows CNG key import failed ({_status_error(status)})")
        return handle

    def _mode(self, nonce: bytes, aad: bytes, tag: bytes | None = None):
        nonce_buffer = _byte_buffer(nonce)
        aad_buffer = _byte_buffer(aad, minimum=max(1, len(aad)))
        tag_buffer = _byte_buffer(tag or b"\x00" * MEDIA_TAG_BYTES, minimum=MEDIA_TAG_BYTES)
        info = _AuthenticatedCipherModeInfo()
        info.cbSize = ctypes.sizeof(_AuthenticatedCipherModeInfo)
        info.dwInfoVersion = self._AUTH_MODE_VERSION
        info.pbNonce = _pointer(nonce_buffer)
        info.cbNonce = len(nonce)
        if aad:
            info.pbAuthData = _pointer(aad_buffer)
            info.cbAuthData = len(aad)
        info.pbTag = _pointer(tag_buffer)
        info.cbTag = MEDIA_TAG_BYTES
        return info, tag_buffer, (nonce_buffer, aad_buffer)

    def encrypt(self, key: bytes, nonce: bytes, plaintext: bytes, aad: bytes) -> tuple[bytes, bytes]:
        if len(nonce) != MEDIA_NONCE_BYTES:
            raise ValueError("AES-GCM requires a 12-byte nonce")
        algorithm = self._open_algorithm()
        handle = None
        try:
            handle = self._key_handle(algorithm, key)
            info, tag_buffer, keepalive = self._mode(nonce, aad)
            input_buffer = _byte_buffer(plaintext, minimum=max(1, len(plaintext)))
            output_buffer = ctypes.create_string_buffer(max(1, len(plaintext)))
            produced = wintypes.ULONG()
            status = self._encrypt(
                handle, ctypes.cast(input_buffer, ctypes.c_void_p), len(plaintext),
                ctypes.byref(info), None, 0, ctypes.cast(output_buffer, ctypes.c_void_p),
                len(plaintext), ctypes.byref(produced), 0,
            )
            del keepalive
            if status != 0 or produced.value != len(plaintext):
                raise MediaKeyUnavailable(f"Windows CNG AES-GCM encryption failed ({_status_error(status)})")
            return ctypes.string_at(output_buffer, produced.value), ctypes.string_at(tag_buffer, MEDIA_TAG_BYTES)
        finally:
            if handle is not None:
                self._destroy(handle)
            self._close(algorithm, 0)

    def decrypt(self, key: bytes, nonce: bytes, ciphertext: bytes, tag: bytes, aad: bytes) -> bytes:
        if len(nonce) != MEDIA_NONCE_BYTES or len(tag) != MEDIA_TAG_BYTES:
            raise MediaFormatError("Invalid AES-GCM nonce or tag length")
        algorithm = self._open_algorithm()
        handle = None
        output_buffer = None
        try:
            handle = self._key_handle(algorithm, key)
            info, _tag_buffer, keepalive = self._mode(nonce, aad, tag)
            input_buffer = _byte_buffer(ciphertext, minimum=max(1, len(ciphertext)))
            output_buffer = ctypes.create_string_buffer(max(1, len(ciphertext)))
            produced = wintypes.ULONG()
            status = self._decrypt(
                handle, ctypes.cast(input_buffer, ctypes.c_void_p), len(ciphertext),
                ctypes.byref(info), None, 0, ctypes.cast(output_buffer, ctypes.c_void_p),
                len(ciphertext), ctypes.byref(produced), 0,
            )
            del keepalive
            if status != 0 or produced.value != len(ciphertext):
                raise MediaAuthenticationError("Encrypted media authentication failed")
            return ctypes.string_at(output_buffer, produced.value)
        except MediaAuthenticationError:
            if output_buffer is not None:
                ctypes.memset(output_buffer, 0, max(1, len(output_buffer)))
            raise
        finally:
            if handle is not None:
                self._destroy(handle)
            self._close(algorithm, 0)


def _mime_is_supported(mime: str) -> bool:
    return mime in {"image/jpeg", "image/png", "image/webp"}


class MediaCrypto:
    """Manage a DPAPI-protected media key and encrypt/decrypt SGIMG files."""

    def __init__(self, root: Path, *, protector: Protector | None = None, filename: str = "media-key.bin"):
        self.root = Path(root).resolve()
        self.key_path = self.root / filename
        self._protector = protector
        self._lock = RLock()
        self._key: bytes | None = None
        self._key_id: str | None = None
        self._error: str | None = None
        self._cipher = None

    def _default_protector(self) -> Protector:
        if self._protector is None:
            self._protector = DPAPIMediaProtector()
        return self._protector

    def _write_key(self, key: bytes, key_id: str) -> None:
        payload = json.dumps({
            "key_id": key_id,
            "key": base64.b64encode(key).decode("ascii"),
        }, separators=(",", ":")).encode("utf-8")
        protected = self._default_protector().protect(payload)
        encoded = MEDIA_KEY_MAGIC + protected
        self.root.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with NamedTemporaryFile(
                dir=self.root, prefix=f".{self.key_path.name}.", suffix=".tmp", delete=False,
            ) as handle:
                temporary = Path(handle.name)
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.key_path)
            temporary = None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _load_existing(self) -> tuple[bytes, str]:
        raw = self.key_path.read_bytes()
        if not raw.startswith(MEDIA_KEY_MAGIC):
            raise MediaKeyUnavailable("Media key file has an unsupported format")
        plain = self._default_protector().unprotect(raw[len(MEDIA_KEY_MAGIC):])
        payload = json.loads(plain.decode("utf-8"))
        if not isinstance(payload, dict) or set(payload) != {"key_id", "key"}:
            raise MediaKeyUnavailable("Media key file is invalid")
        key_id = payload["key_id"]
        if not isinstance(key_id, str) or not KEY_ID_PATTERN.fullmatch(key_id):
            raise MediaKeyUnavailable("Media key identifier is invalid")
        try:
            key = base64.b64decode(payload["key"], validate=True)
        except (TypeError, ValueError) as error:
            raise MediaKeyUnavailable("Media key material is invalid") from error
        if len(key) != MEDIA_KEY_BYTES:
            raise MediaKeyUnavailable("Media key material has an invalid length")
        return key, key_id

    def _ensure_key(self, *, create: bool) -> tuple[bytes, str]:
        with self._lock:
            if self._key is not None and self._key_id is not None:
                return self._key, self._key_id
            try:
                if self.key_path.exists():
                    self._key, self._key_id = self._load_existing()
                elif create:
                    key = secrets.token_bytes(MEDIA_KEY_BYTES)
                    key_id = secrets.token_hex(MEDIA_KEY_ID_BYTES // 2)
                    self._write_key(key, key_id)
                    self._key, self._key_id = key, key_id
                else:
                    raise MediaKeyUnavailable("Media key is unavailable")
                self._error = None
                return self._key, self._key_id
            except MediaKeyUnavailable:
                raise
            except (OSError, UnicodeDecodeError, ValueError, json.JSONDecodeError) as error:
                self._error = type(error).__name__
                raise MediaKeyUnavailable("Media key is unavailable") from error

    @property
    def key_id(self) -> str | None:
        try:
            return self._ensure_key(create=False)[1]
        except MediaKeyUnavailable:
            return self._key_id

    @property
    def available(self) -> bool:
        try:
            self._ensure_key(create=True)
            return True
        except MediaKeyUnavailable:
            return False

    def _cng(self):
        if self._cipher is None:
            try:
                self._cipher = CNGAESGCM()
            except OSError as error:
                raise MediaKeyUnavailable("Windows CNG AES-GCM is unavailable") from error
        return self._cipher

    def encrypt(self, plaintext: bytes, mime_type: str = "image/jpeg", *, nonce: bytes | None = None) -> bytes:
        if not _mime_is_supported(mime_type):
            raise ValueError("Unsupported media MIME type")
        key, key_id = self._ensure_key(create=True)
        nonce = secrets.token_bytes(MEDIA_NONCE_BYTES) if nonce is None else bytes(nonce)
        if len(nonce) != MEDIA_NONCE_BYTES:
            raise ValueError("Encrypted media nonce must be 12 bytes")
        mime_bytes = mime_type.encode("ascii")
        header = (
            MEDIA_MAGIC
            + bytes([MEDIA_VERSION])
            + key_id.encode("ascii")
            + nonce
            + len(mime_bytes).to_bytes(2, "big")
            + mime_bytes
        )
        ciphertext, tag = self._cng().encrypt(key, nonce, plaintext, header)
        return header + ciphertext + tag

    @staticmethod
    def parse(blob: bytes) -> tuple[str, bytes, int, bytes, str, bytes, bytes]:
        if not isinstance(blob, (bytes, bytearray, memoryview)):
            raise MediaFormatError("Encrypted media must be bytes")
        data = bytes(blob)
        minimum = len(MEDIA_MAGIC) + 1 + MEDIA_KEY_ID_BYTES + MEDIA_NONCE_BYTES + 2 + MEDIA_TAG_BYTES
        if len(data) < minimum or not data.startswith(MEDIA_MAGIC):
            raise MediaFormatError("Encrypted media magic is invalid")
        offset = len(MEDIA_MAGIC)
        version = data[offset]
        offset += 1
        if version != MEDIA_VERSION:
            raise MediaFormatError("Encrypted media version is unsupported")
        key_id_bytes = data[offset:offset + MEDIA_KEY_ID_BYTES]
        offset += MEDIA_KEY_ID_BYTES
        try:
            key_id = key_id_bytes.decode("ascii")
        except UnicodeDecodeError as error:
            raise MediaFormatError("Encrypted media key identifier is invalid") from error
        if not KEY_ID_PATTERN.fullmatch(key_id):
            raise MediaFormatError("Encrypted media key identifier is invalid")
        nonce = data[offset:offset + MEDIA_NONCE_BYTES]
        offset += MEDIA_NONCE_BYTES
        mime_length = int.from_bytes(data[offset:offset + 2], "big")
        offset += 2
        if not 1 <= mime_length <= 64 or len(data) < offset + mime_length + MEDIA_TAG_BYTES:
            raise MediaFormatError("Encrypted media MIME header is invalid")
        try:
            mime_type = data[offset:offset + mime_length].decode("ascii")
        except UnicodeDecodeError as error:
            raise MediaFormatError("Encrypted media MIME header is invalid") from error
        if not _mime_is_supported(mime_type):
            raise MediaFormatError("Encrypted media MIME type is unsupported")
        offset += mime_length
        header = data[:offset]
        ciphertext = data[offset:-MEDIA_TAG_BYTES]
        tag = data[-MEDIA_TAG_BYTES:]
        return key_id, bytes(key_id_bytes), nonce, header, mime_type, ciphertext, tag

    def inspect_key_id(self, blob: bytes) -> str | None:
        try:
            return self.parse(blob)[0]
        except MediaFormatError:
            return None

    def decrypt(self, blob: bytes) -> tuple[str, bytes]:
        key_id, _raw_key_id, nonce, header, mime_type, ciphertext, tag = self.parse(blob)
        key, current_key_id = self._ensure_key(create=False)
        if key_id != current_key_id:
            raise MediaAuthenticationError("Encrypted media belongs to an unavailable key")
        return mime_type, self._cng().decrypt(key, nonce, ciphertext, tag, header)
