"""Check optional memory and storage floors before admitting a worker."""

import os
from pathlib import Path
import shutil
import sys


def resource_policy(value: dict) -> dict:
    limits = {"max_workers": 2, "min_free_disk_mb": 0, "min_free_memory_mb": 0}
    if not isinstance(value, dict) or set(value) - set(limits):
        raise ValueError("Invalid resource settings")
    limits.update(value)
    if any(type(item) is not int or item < 0 for item in limits.values()) or not 1 <= limits["max_workers"] <= 16:
        raise ValueError("Use 1 to 16 workers and nonnegative memory and storage limits")
    return limits


def resource_blocker(state: Path, checkout: Path, policy: dict) -> str | None:
    if policy["min_free_disk_mb"]:
        paths = (state, checkout) if checkout.exists() else (state,)
        if any(shutil.disk_usage(path).free // (1024 * 1024) < policy["min_free_disk_mb"] for path in paths):
            return "low_free_storage"
    if policy["min_free_memory_mb"]:
        available = _available_memory()
        if available is None:
            return "free_memory_could_not_be_verified"
        if available // (1024 * 1024) < policy["min_free_memory_mb"]:
            return "low_free_memory"
    return None


def _available_memory() -> int | None:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class MemoryStatus(ctypes.Structure):
            _fields_ = [("length", wintypes.DWORD), ("load", wintypes.DWORD), ("total", ctypes.c_ulonglong),
                        ("available", ctypes.c_ulonglong), ("page_total", ctypes.c_ulonglong),
                        ("page_available", ctypes.c_ulonglong), ("virtual_total", ctypes.c_ulonglong),
                        ("virtual_available", ctypes.c_ulonglong), ("reserved", ctypes.c_ulonglong)]

        status = MemoryStatus()
        status.length = ctypes.sizeof(status)
        query = ctypes.WinDLL("kernel32", use_last_error=True).GlobalMemoryStatusEx
        query.argtypes = (ctypes.POINTER(MemoryStatus),)
        query.restype = wintypes.BOOL
        return status.available if query(ctypes.byref(status)) else None
    if sys.platform.startswith("linux"):
        try:
            for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
        except (OSError, ValueError, IndexError):
            pass
    return None
