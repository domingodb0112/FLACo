"""Utilidades de Windows: cifrado DPAPI (por usuario) y procesos hijos que mueren con la app."""

from __future__ import annotations

import ctypes
from ctypes import wintypes

_crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_UI_FORBIDDEN = 0x1
_KILL_ON_JOB_CLOSE = 0x2000
_EXTENDED_LIMIT_INFORMATION = 9


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_char))]


class _JobLimits(ctypes.Structure):
    _fields_ = [
        ("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64), ("flags", wintypes.DWORD),
        ("min_ws", ctypes.c_size_t), ("max_ws", ctypes.c_size_t), ("active", wintypes.DWORD),
        ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD),
        ("io", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4),
    ]


_kernel32.CreateJobObjectW.restype = wintypes.HANDLE
_kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
_kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
_kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
_kernel32.LocalFree.argtypes = [ctypes.c_void_p]


def _crypt(function: str, data: bytes) -> bytes:
    buffer = ctypes.create_string_buffer(data, len(data))
    source = _Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    target = _Blob()
    if not getattr(_crypt32, function)(
        ctypes.byref(source), None, None, None, None, _UI_FORBIDDEN, ctypes.byref(target)
    ):
        raise OSError(ctypes.get_last_error(), f"{function} falló")
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        _kernel32.LocalFree(ctypes.cast(target.data, ctypes.c_void_p))


def protect(text: str) -> bytes:
    """Cifra para el usuario actual de Windows; otra cuenta u otra PC no puede descifrarlo."""
    return _crypt("CryptProtectData", text.encode("utf-8"))


def unprotect(data: bytes) -> str:
    return _crypt("CryptUnprotectData", data).decode("utf-8")


def kill_with_parent(process_handle: int) -> int:
    """Liga el proceso a un Job: si la app termina, aunque sea por un fallo, Windows lo cierra.

    Devuelve el identificador del Job, que debe seguir abierto mientras viva la app.
    """
    job = _kernel32.CreateJobObjectW(None, None)
    if not job:
        raise OSError(ctypes.get_last_error(), "CreateJobObject falló")
    limits = _JobLimits(flags=_KILL_ON_JOB_CLOSE)
    if not (
        _kernel32.SetInformationJobObject(
            job, _EXTENDED_LIMIT_INFORMATION, ctypes.byref(limits), ctypes.sizeof(limits))
        and _kernel32.AssignProcessToJobObject(job, process_handle)
    ):
        error = ctypes.get_last_error()
        _kernel32.CloseHandle(job)
        raise OSError(error, "no se pudo ligar slskd a la app")
    return int(job)


def close_handle(handle: int) -> None:
    _kernel32.CloseHandle(handle)
