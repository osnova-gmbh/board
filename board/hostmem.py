"""This host's memory: how much it has and how much is free now. Pure standard library, so scripts/pre_pr_check.py can
load it without the rest of the board.

26 Dec 2026: a 16 GB VPS board without swap ran out of memory twice in an hour. local_runs_max counts agent runs, not
the pytest workers each run starts (six at about 2 GB each was the fixed default), so four local runs could still ask
for 40 GB. The worker count now follows the host's memory, and no new local run starts while memory is short."""
import ctypes
import sys

GB = 1024 ** 3
GB_PER_WORKER = 4          # one pytest worker for every 4 GB of RAM
MAX_DEFAULT_WORKERS = 6    # the old fixed default stays the upper end on a large machine


def parse_meminfo(text: str) -> tuple[int, int] | None:
    """(total, available) bytes from the text of /proc/meminfo. MemAvailable, else MemFree. A line that isn't
    "Name: number [kB]" is skipped; it must not throw away the lines that are fine."""
    info: dict[str, int] = {}
    for line in text.splitlines():
        name, sep, rest = line.partition(":")
        parts = rest.split()
        if not sep or not parts:
            continue
        try:
            value = int(parts[0])
        except ValueError:
            continue
        info[name.strip()] = value * 1024 if parts[1:2] == ["kB"] else value
    total = info.get("MemTotal")
    free = info.get("MemAvailable", info.get("MemFree"))
    return (total, free) if total and free is not None else None


def _linux() -> tuple[int, int] | None:
    try:
        with open("/proc/meminfo", encoding="ascii", errors="replace") as f:
            return parse_meminfo(f.read())
    except OSError:
        return None


def _windows() -> tuple[int, int] | None:
    class Status(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong), ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong), ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong), ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong), ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
    status = Status()
    status.dwLength = ctypes.sizeof(Status)
    try:
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):  # type: ignore[attr-defined]
            return None
    except (AttributeError, OSError):
        return None
    return int(status.ullTotalPhys), int(status.ullAvailPhys)


def memory() -> tuple[int, int] | None:
    """(total, available) bytes of RAM on this host, or None where it can't be read."""
    if sys.platform.startswith("linux"):
        return _linux()
    if sys.platform == "win32":
        return _windows()
    return None


def default_workers(total: int | None = None) -> int:
    """pytest workers that fit this host: one per GB_PER_WORKER of RAM, at least 1, at most MAX_DEFAULT_WORKERS.
    MAX_DEFAULT_WORKERS where the memory can't be read."""
    if total is None:
        mem = memory()
        total = mem[0] if mem else None
    if not total:
        return MAX_DEFAULT_WORKERS
    return max(1, min(MAX_DEFAULT_WORKERS, int(total // (GB_PER_WORKER * GB))))


def available_mb() -> int | None:
    """Free memory in MB now, or None where it can't be read."""
    mem = memory()
    return int(mem[1] // (1024 * 1024)) if mem else None
