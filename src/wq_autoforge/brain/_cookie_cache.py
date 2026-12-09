"""Protect persisted session cookies with Windows Data Protection."""

import base64
import json
import os


def _dpapi(data: bytes, *, decrypt: bool) -> bytes:
    import ctypes as c
    from ctypes import wintypes as w

    class Blob(c.Structure):
        _fields_ = [("size", w.DWORD), ("data", c.POINTER(c.c_ubyte))]

    buffer = (c.c_ubyte * len(data)).from_buffer_copy(data)
    source, target = Blob(len(data), buffer), Blob()
    crypt = c.WinDLL("crypt32", use_last_error=True)
    transform = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    transform.argtypes = [c.POINTER(Blob), c.c_void_p, c.c_void_p, c.c_void_p,
                          c.c_void_p, w.DWORD, c.POINTER(Blob)]
    transform.restype = w.BOOL
    if not transform(c.byref(source), None, None, None, None, 1, c.byref(target)):
        raise OSError("Could not access the Windows-protected BRAIN session cache")
    try:
        return c.string_at(target.data, target.size)
    finally:
        free = c.WinDLL("kernel32").LocalFree
        free.argtypes = [c.c_void_p]
        free.restype = c.c_void_p
        free(target.data)


def encode_cookies(rows: list[dict]) -> str:
    raw = json.dumps(rows, allow_nan=False).encode("utf-8")
    if os.name == "nt":
        raw = _dpapi(raw, decrypt=False)
    # On POSIX the atomic writer creates a mode-0600 cache file.
    return base64.b64encode(raw).decode("ascii")


def decode_cookies(blob: str) -> list[dict]:
    raw = base64.b64decode(blob, validate=True)
    if os.name == "nt":
        raw = _dpapi(raw, decrypt=True)
    return json.loads(raw)
