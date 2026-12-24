import ctypes
from ctypes import wintypes


class WindowsVault:
    @staticmethod
    def _targets(service, account):
        if service == "Shiguang.MCP" and account.startswith("agents/"):
            return (f"{service}/{account}",)
        if service == "Shiguang.MCP" and account == "default":
            return (service, f"{account}@{service}", f"{service}/{account}")
        return (service, f"{account}@{service}")

    @staticmethod
    def _owns_target(library, target, account):
        entry = ctypes.POINTER(_Credential)()
        if not library.CredReadW(ctypes.c_wchar_p(target), 1, 0, ctypes.byref(entry)):
            if ctypes.get_last_error() == 1168:
                return False
            raise OSError("Windows Credential Manager read failed")
        try:
            return entry.contents.username == account
        finally:
            library.CredFree(entry)

    def delete(self, service, account):
        if not hasattr(ctypes, "WinDLL"):
            raise OSError("Windows Credential Manager is unavailable")
        library = ctypes.WinDLL("advapi32", use_last_error=True)
        delete = library.CredDeleteW
        delete.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD)
        delete.restype = wintypes.BOOL
        for target in self._targets(service, account):
            if target == service and not self._owns_target(library, target, account):
                continue
            if not delete(target, 1, 0) and ctypes.get_last_error() != 1168:
                raise OSError("Windows Credential Manager delete failed")

    def get(self, service: str, account: str) -> str | None:
        if not hasattr(ctypes, "WinDLL"):
            return None
        library = ctypes.WinDLL("advapi32", use_last_error=True)
        read = library.CredReadW
        pointer = ctypes.POINTER(_Credential)
        read.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(pointer))
        read.restype = wintypes.BOOL
        release = library.CredFree
        release.argtypes = (ctypes.c_void_p,)
        release.restype = None
        for target in self._targets(service, account):
            entry = pointer()
            if not read(target, 1, 0, ctypes.byref(entry)):
                if ctypes.get_last_error() == 1168:
                    continue
                raise OSError("Windows Credential Manager read failed")
            try:
                if entry.contents.username == account:
                    blob = ctypes.string_at(entry.contents.blob, entry.contents.size)
                    try:
                        return blob.decode("utf-16")
                    except UnicodeDecodeError:
                        return blob.decode("utf-8")
            finally:
                release(entry)
        return None

    def set(self, service: str, account: str, secret: str) -> None:
        if not hasattr(ctypes, "WinDLL"):
            raise OSError("Windows Credential Manager is unavailable")
        if (
            not service or not account or not secret
            or any(ord(char) < 33 or ord(char) == 127 for char in service)
            or any(ord(char) < 33 or ord(char) == 127 for char in account)
            or any((ord(char) < 32 and char != "\n") or ord(char) == 127 for char in secret)
        ):
            raise ValueError("Invalid vault credential fields")
        raw = secret.encode("utf-16-le")
        if len(raw) > 2560:
            raise ValueError("Vault credential exceeds Windows size limit")
        library = ctypes.WinDLL("advapi32", use_last_error=True)
        write = library.CredWriteW
        write.argtypes = (ctypes.POINTER(_Credential), wintypes.DWORD)
        write.restype = wintypes.BOOL
        buffer = ctypes.create_string_buffer(raw, len(raw))
        targets = self._targets(service, account)
        target = targets[-1]
        if service == "Shiguang.MCP" and account == "default":
            # Rotate in place, retaining the original lookup order for existing clients.
            target = next((slot for slot in targets if self._owns_target(library, slot, account)), targets[1])
        entry = _Credential(
            flags=0,
            type=1,
            target=target,
            comment=None,
            last_written=wintypes.FILETIME(0, 0),
            size=len(raw),
            blob=ctypes.cast(buffer, ctypes.c_void_p),
            persist=2,
            attribute_count=0,
            attributes=None,
            alias=None,
            username=account,
        )
        if not write(ctypes.byref(entry), 0):
            raise OSError("Windows Credential Manager write failed")


class _Credential(ctypes.Structure):
    _fields_ = [
        ("flags", wintypes.DWORD), ("type", wintypes.DWORD),
        ("target", wintypes.LPWSTR), ("comment", wintypes.LPWSTR),
        ("last_written", wintypes.FILETIME), ("size", wintypes.DWORD),
        ("blob", ctypes.c_void_p), ("persist", wintypes.DWORD),
        ("attribute_count", wintypes.DWORD), ("attributes", ctypes.c_void_p),
        ("alias", wintypes.LPWSTR), ("username", wintypes.LPWSTR),
    ]
