"""What holds Windows' commit memory, for the log when a program cannot be started for lack of it.

Everything is asked of Windows from inside this process: at such a moment no other program, such as
`tasklist`, could be started to ask.
"""

from __future__ import annotations

import ctypes
import os
from collections import defaultdict
from ctypes import wintypes

_SYSTEM_PROCESS_INFORMATION = 5
_LENGTH_MISMATCH = 0xC0000004


class _Name(ctypes.Structure):
    _fields_ = [("length", wintypes.USHORT), ("maximum", wintypes.USHORT), ("buffer", ctypes.c_void_p)]


class _Process(ctypes.Structure):
    """The start of SYSTEM_PROCESS_INFORMATION, up to the process's private (committed) bytes."""
    _fields_ = [("next", wintypes.ULONG), ("threads", wintypes.ULONG), ("reserved", ctypes.c_int64 * 6),
                ("name", _Name), ("priority", wintypes.LONG), ("pid", ctypes.c_void_p),
                ("parent", ctypes.c_void_p), ("handles", wintypes.ULONG), ("session", wintypes.ULONG),
                ("key", ctypes.c_void_p), ("sizes", ctypes.c_size_t * 2), ("faults", wintypes.ULONG),
                ("counters", ctypes.c_size_t * 8), ("private", ctypes.c_size_t)]


class _Status(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("load", wintypes.DWORD), ("ram", ctypes.c_uint64),
                ("ram_free", ctypes.c_uint64), ("limit", ctypes.c_uint64), ("limit_free", ctypes.c_uint64),
                ("virtual", ctypes.c_uint64), ("virtual_free", ctypes.c_uint64), ("extended", ctypes.c_uint64)]


def processes() -> list[tuple[str, int]]:
    """(name, committed bytes) of every process, those of other users and WSL's too."""
    query = ctypes.WinDLL("ntdll").NtQuerySystemInformation
    query.restype = wintypes.ULONG
    size = wintypes.ULONG(1 << 20)
    while True:
        buffer = ctypes.create_string_buffer(size.value)
        status = query(_SYSTEM_PROCESS_INFORMATION, buffer, len(buffer), ctypes.byref(size))
        if status == 0:
            break
        if status != _LENGTH_MISMATCH:
            raise OSError(f"NtQuerySystemInformation: {status:#x}")
        size.value += 1 << 16   # processes may start between the two calls
    found, at = [], 0
    while True:
        p = _Process.from_buffer(buffer, at)
        name = ctypes.wstring_at(p.name.buffer, p.name.length // 2) if p.name.buffer else "Idle"
        found.append((name, p.private))
        if not p.next:
            return found
        at += p.next


def report(top: int = 8) -> str:
    """One line: the commit limit, what is left of it, and the programs that hold the most, each with
    all its processes together. "" where Windows cannot be asked: this is only for the log."""
    if os.name != "nt":
        return ""
    try:
        status = _Status(size=ctypes.sizeof(_Status))
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return ""
        held: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        for name, private in processes():
            held[name][0] += private
            held[name][1] += 1
        biggest = sorted(held.items(), key=lambda item: -item[1][0])[:top]
        gb = 1 << 30
        return (f"commit memory free {status.limit_free / gb:.1f} of {status.limit / gb:.1f} GB, "
                f"RAM free {status.ram_free / gb:.1f} GB; most held by "
                + ", ".join(f"{name} {total / gb:.1f} GB" + (f" ({n} processes)" if n > 1 else "")
                            for name, (total, n) in biggest))
    except Exception as e:  # noqa: BLE001 - a diagnosis must never add a failure of its own
        return f"(what holds the memory could not be read: {e})"
