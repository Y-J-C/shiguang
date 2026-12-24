"""Locally protected personal sensitive terms (Windows DPAPI by default)."""

from __future__ import annotations

import ctypes
from hashlib import sha256
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import Protocol


MAGIC = b"SGKW1\x00"
MAX_TERMS = 200
MAX_TERM_LENGTH = 200


class PrivacyStorageUnavailable(RuntimeError):
    """Raised when the protected local keyword store cannot be read or written."""


class Protector(Protocol):
    def protect(self, data: bytes) -> bytes: ...

    def unprotect(self, data: bytes) -> bytes: ...


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


class DPAPIProtector:
    """Protect bytes with the current Windows user's DPAPI key."""

    _ENTROPY = b"Shiguang.Privacy.Keywords.v1"
    _UI_FORBIDDEN = 0x01

    def __init__(self):
        if os.name != "nt" or not hasattr(ctypes, "WinDLL"):
            raise OSError("Windows DPAPI is unavailable")
        self._crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._protect = self._crypt32.CryptProtectData
        self._protect.argtypes = (
            ctypes.POINTER(_DataBlob), ctypes.c_wchar_p, ctypes.POINTER(_DataBlob),
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(_DataBlob),
        )
        self._protect.restype = ctypes.c_int
        self._unprotect = self._crypt32.CryptUnprotectData
        self._unprotect.argtypes = (
            ctypes.POINTER(_DataBlob), ctypes.POINTER(ctypes.c_wchar_p), ctypes.POINTER(_DataBlob),
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(_DataBlob),
        )
        self._unprotect.restype = ctypes.c_int
        self._free = self._kernel32.LocalFree
        self._free.argtypes = (ctypes.c_void_p,)
        self._free.restype = ctypes.c_void_p

    def _blob(self, data: bytes):
        buffer = ctypes.create_string_buffer(data, max(1, len(data)))
        return buffer, _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))

    def _call(self, function, data: bytes) -> bytes:
        buffer, source = self._blob(data)
        entropy_buffer, entropy = self._blob(self._ENTROPY)
        output = _DataBlob()
        ok = function(
            ctypes.byref(source), "Shiguang personal terms" if function is self._protect else None,
            ctypes.byref(entropy), None, None, self._UI_FORBIDDEN, ctypes.byref(output),
        )
        del buffer, entropy_buffer
        if not ok:
            raise OSError(f"Windows DPAPI call failed ({ctypes.get_last_error()})")
        try:
            return ctypes.string_at(output.pbData, output.cbData)
        finally:
            self._free(output.pbData)

    def protect(self, data: bytes) -> bytes:
        return self._call(self._protect, data)

    def unprotect(self, data: bytes) -> bytes:
        return self._call(self._unprotect, data)


class _FallbackProtector:
    """Non-Windows fallback; never used as a claim of DPAPI protection."""

    def protect(self, data: bytes) -> bytes:
        key = b"Shiguang-local-personal-terms-v1"
        return bytes(byte ^ key[index % len(key)] for index, byte in enumerate(data))

    def unprotect(self, data: bytes) -> bytes:
        return self.protect(data)


def default_protector() -> Protector:
    if os.name == "nt" and hasattr(ctypes, "WinDLL"):
        return DPAPIProtector()
    return _FallbackProtector()


def _validate_term(term: str) -> str:
    if not isinstance(term, str):
        raise ValueError("Invalid personal term")
    value = term.strip()
    if not 1 <= len(value) <= MAX_TERM_LENGTH or "\0" in value or any(ord(char) < 32 for char in value):
        raise ValueError("Invalid personal term")
    return value


class PersonalTermStore:
    """Encrypted local storage for literal personal sensitive terms."""

    def __init__(self, root: Path, *, protector: Protector | None = None, filename: str = "privacy-keywords.bin"):
        self.root = Path(root).resolve()
        self.path = self.root / filename
        self._protector = protector
        self._lock = Lock()
        self._cache_signature: tuple[int, int] | None = None
        self._cache: tuple[str, ...] = ()

    def _crypto(self) -> Protector:
        if self._protector is None:
            self._protector = default_protector()
        return self._protector

    def _signature(self) -> tuple[int, int] | None:
        try:
            stat = self.path.stat()
        except FileNotFoundError:
            return None
        except OSError as error:
            raise PrivacyStorageUnavailable("Unable to inspect personal term store") from error
        return stat.st_mtime_ns, stat.st_size

    def _read_unlocked(self) -> tuple[str, ...]:
        signature = self._signature()
        if signature is None:
            self._cache_signature = None
            self._cache = ()
            return ()
        if signature == self._cache_signature:
            return self._cache
        try:
            raw = self.path.read_bytes()
        except OSError as error:
            raise PrivacyStorageUnavailable("Unable to read personal term store") from error
        if not raw.startswith(MAGIC):
            raise PrivacyStorageUnavailable("Personal term store has an unsupported format")
        try:
            plain = self._crypto().unprotect(raw[len(MAGIC):])
            lines = plain.decode("utf-8").splitlines()
        except (OSError, UnicodeDecodeError, ValueError) as error:
            raise PrivacyStorageUnavailable("Unable to decrypt personal term store") from error
        terms = []
        for line in lines:
            if not line:
                continue
            value = _validate_term(line)
            if value.casefold() not in {item.casefold() for item in terms}:
                terms.append(value)
        self._cache_signature = signature
        self._cache = tuple(terms[:MAX_TERMS])
        return self._cache

    def _write_unlocked(self, terms: tuple[str, ...]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            payload = MAGIC + self._crypto().protect("\n".join(terms).encode("utf-8"))
        except (OSError, ValueError) as error:
            raise PrivacyStorageUnavailable("Unable to encrypt personal term store") from error
        temporary = None
        try:
            with NamedTemporaryFile(dir=self.root, prefix=f".{self.path.name}.", suffix=".tmp", delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            temporary = None
        except OSError as error:
            raise PrivacyStorageUnavailable("Unable to write personal term store") from error
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
        self._cache_signature = self._signature()
        self._cache = terms

    def terms(self) -> tuple[str, ...]:
        with self._lock:
            return self._read_unlocked()

    def count(self) -> int:
        return len(self.terms())

    def summaries(self) -> list[dict]:
        terms = self.terms()
        return [
            {
                "id": sha256(term.casefold().encode("utf-8")).hexdigest()[:16],
                "summary": _mask(term),
                "length": len(term),
            }
            for term in terms
        ]

    def add(self, term: str) -> bool:
        value = _validate_term(term)
        with self._lock:
            terms = list(self._read_unlocked())
            folded = value.casefold()
            if any(item.casefold() == folded for item in terms):
                return False
            if len(terms) >= MAX_TERMS:
                raise ValueError("Too many personal terms")
            terms.append(value)
            self._write_unlocked(tuple(terms))
            return True

    def remove(self, *, identifier: str | None = None, term: str | None = None) -> bool:
        if identifier is None and term is None:
            raise ValueError("Missing personal term identifier")
        with self._lock:
            terms = list(self._read_unlocked())
            before = len(terms)
            if identifier is not None:
                terms = [
                    item for item in terms
                    if sha256(item.casefold().encode("utf-8")).hexdigest()[:16] != identifier
                ]
            else:
                folded = _validate_term(term).casefold()
                terms = [item for item in terms if item.casefold() != folded]
            if len(terms) == before:
                return False
            self._write_unlocked(tuple(terms))
            return True

    def clear(self) -> bool:
        """Delete the encrypted local term file and discard cached plaintext."""

        with self._lock:
            existed = self.path.exists()
            try:
                self.path.unlink(missing_ok=True)
                if self.root.is_dir():
                    for temporary in self.root.glob(f".{self.path.name}.*.tmp"):
                        temporary.unlink(missing_ok=True)
            except OSError as error:
                raise PrivacyStorageUnavailable("Unable to clear personal term store") from error
            self._cache_signature = None
            self._cache = ()
            return existed


def _mask(term: str) -> str:
    if len(term) <= 2:
        return "*" * len(term)
    return f"{term[0]}***{term[-1]}"
