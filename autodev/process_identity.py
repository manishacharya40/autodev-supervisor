"""Read a process identity and status without signaling it."""

import os
from pathlib import Path
import sys


def process_identity(pid: int) -> tuple[str, str | None]:
    """Return live, gone, or unknown and an OS creation identifier."""
    if type(pid) is not int or pid <= 0:
        return "unknown", None
    if os.name == "nt":
        return _windows_identity(pid)
    if sys.platform.startswith("linux"):
        try:
            raw = (Path("/proc") / str(pid) / "stat").read_text(encoding="ascii")
            fields = raw.rsplit(")", 1)[1].split()
            return ("gone" if fields[0] == "Z" else "live"), fields[19]
        except FileNotFoundError:
            return "gone", None
        except (OSError, ValueError, IndexError):
            return "unknown", None
    return "unknown", None


def _windows_identity(pid: int) -> tuple[str, str | None]:
    import ctypes
    from ctypes import wintypes

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    api.OpenProcess.restype = wintypes.HANDLE
    api.CloseHandle.argtypes = (wintypes.HANDLE,)
    api.GetProcessTimes.argtypes = (wintypes.HANDLE, *(ctypes.POINTER(wintypes.FILETIME),) * 4)
    api.GetProcessTimes.restype = wintypes.BOOL
    api.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    api.GetExitCodeProcess.restype = wintypes.BOOL
    handle = api.OpenProcess(0x1000, False, pid)
    if not handle:
        return ("gone", None) if ctypes.get_last_error() == 87 else ("unknown", None)
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        result = wintypes.DWORD()
        if (not api.GetProcessTimes(handle, *(ctypes.byref(item) for item in times))
                or not api.GetExitCodeProcess(handle, ctypes.byref(result))):
            return "unknown", None
        identity = str((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)
        return ("live" if result.value == 259 else "gone"), identity
    finally:
        api.CloseHandle(handle)
