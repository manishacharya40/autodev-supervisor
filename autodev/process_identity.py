"""Inspect a worker and stop it only through an identity-verified OS handle."""

import os
from pathlib import Path
import select
import signal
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


def stop_expired_worker(pid: int, identity: str) -> bool:
    """Return whether the exact recorded process is confirmed to have exited."""
    if type(pid) is not int or pid <= 0 or not identity:
        return False
    if os.name == "nt":
        state, current = _windows_identity(pid, stop_identity=identity)
        return state == "gone" or (state == "live" and bool(current) and current != identity)
    if sys.platform.startswith("linux") and hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"):
        try:
            descriptor = os.pidfd_open(pid)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        try:
            state, current = process_identity(pid)
            if state == "gone" or (state == "live" and current and current != identity):
                return True
            if (state, current) != ("live", identity):
                return False
            signal.pidfd_send_signal(descriptor, signal.SIGKILL)
            poll = select.poll()
            poll.register(descriptor, select.POLLIN)
            return any(event & select.POLLIN for _, event in poll.poll(3000))
        except ProcessLookupError:
            return True
        except OSError:
            return False
        finally:
            os.close(descriptor)
    return False


def _windows_identity(pid: int, *, stop_identity: str | None = None) -> tuple[str, str | None]:
    import ctypes
    from ctypes import wintypes

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    api.OpenProcess.restype = wintypes.HANDLE
    api.CloseHandle.argtypes = (wintypes.HANDLE,)
    api.GetProcessTimes.argtypes = (wintypes.HANDLE, *(ctypes.POINTER(wintypes.FILETIME),) * 4)
    api.GetProcessTimes.restype = wintypes.BOOL
    api.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    api.WaitForSingleObject.restype = wintypes.DWORD
    api.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
    api.TerminateProcess.restype = wintypes.BOOL
    access = 0x1000 | 0x00100000  # Query limited information and synchronize.
    if stop_identity is not None:
        access |= 0x0001  # Terminate.
    handle = api.OpenProcess(access, False, pid)
    if not handle:
        return ("gone", None) if ctypes.get_last_error() == 87 else ("unknown", None)
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not api.GetProcessTimes(handle, *(ctypes.byref(item) for item in times)):
            return "unknown", None
        identity = str((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)
        result = api.WaitForSingleObject(handle, 0)
        if result == 0:
            return "gone", identity
        if result != 258:
            return "unknown", None
        if stop_identity is not None and identity == stop_identity:
            api.TerminateProcess(handle, 1)
            if api.WaitForSingleObject(handle, 3000) == 0:
                return "gone", identity
        return "live", identity
    finally:
        api.CloseHandle(handle)
