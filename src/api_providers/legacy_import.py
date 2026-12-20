"""Reads v1 credentials for SettingsStore.migrate_legacy. The v1 code itself lives in archive/legacy_v1."""
import base64
import sys

DPAPI_AVAILABLE = sys.platform == "win32"

if DPAPI_AVAILABLE:
    import ctypes
    from ctypes import POINTER, Structure, c_wchar_p
    from ctypes.wintypes import DWORD

    class DATA_BLOB(Structure):
        _fields_ = [("cbData", DWORD), ("pbData", POINTER(ctypes.c_byte))]


def _from_base64(value):
    try:
        return base64.b64decode(value.encode()).decode()
    except Exception:
        return value


def decrypt_key(encrypted_key: str) -> str:
    """Decrypt a v1 key with Windows DPAPI. Unchanged v1 behaviour: base64 is tried when DPAPI is
    unavailable or fails, and the input is returned unchanged when nothing works (the caller treats
    an unchanged value as a failed decryption)."""
    if not DPAPI_AVAILABLE:
        return _from_base64(encrypted_key)
    try:
        encrypted_bytes = base64.b64decode(encrypted_key.encode())
        data_in = DATA_BLOB()
        data_in.pbData = ctypes.cast(ctypes.create_string_buffer(encrypted_bytes), POINTER(ctypes.c_byte))
        data_in.cbData = len(encrypted_bytes)
        data_out = DATA_BLOB()
        result = ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(data_in), c_wchar_p(None), None, None, None, 0, ctypes.byref(data_out))
        if not result:
            return _from_base64(encrypted_key)
        try:
            return ctypes.string_at(data_out.pbData, data_out.cbData).decode("utf-8")
        finally:
            ctypes.windll.kernel32.LocalFree(data_out.pbData)
    except Exception:
        return _from_base64(encrypted_key)
