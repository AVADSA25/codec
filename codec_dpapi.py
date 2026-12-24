"""Windows' own encryption for one user's secrets (DPAPI), used by codec_keychain in place of the macOS Keychain.

Windows derives the key from the user's account and keeps it: what `protect` returns can only be read back by the
same Windows account on the same computer, so a copied file is worthless elsewhere. `name` is mixed in, so the blob
of one secret does not open under the name of another. Windows only, standard library only.
"""
import ctypes

_UI_FORBIDDEN = 0x1     # a background service cannot answer a dialog: fail instead


class _Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def _call(function: str, data: bytes, name: str) -> bytes:
    fn = getattr(ctypes.WinDLL("crypt32", use_last_error=True), function)
    free = ctypes.WinDLL("kernel32").LocalFree
    free.argtypes = [ctypes.c_void_p]
    fn.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p,
                   ctypes.c_uint32, ctypes.POINTER(_Blob)]
    fn.restype = ctypes.c_int
    extra = name.encode("utf-8")
    data_buf, extra_buf = ctypes.create_string_buffer(data), ctypes.create_string_buffer(extra)
    out = _Blob()
    if not fn(_Blob(len(data), ctypes.addressof(data_buf)), None, _Blob(len(extra), ctypes.addressof(extra_buf)),
              None, None, _UI_FORBIDDEN, out):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(out.data, out.size)
    finally:
        free(out.data)


def protect(data: bytes, name: str) -> bytes:
    return _call("CryptProtectData", data, name)


def unprotect(blob: bytes, name: str) -> bytes:
    """Raises OSError when this account cannot open it, or it was stored under another name."""
    return _call("CryptUnprotectData", blob, name)
