"""Read-only operational diagnostics: disk pressure, local .gemini footprint, host memory, last housekeeping run.

    uv run python -I scripts/health_report.py [--json] [--data DIR] [--gemini-dir DIR]

--data names the board's data folder (default: BOARD_DATA of the environment, else ./data); only its
housekeeping.jsonl is read. --gemini-dir names the folder that holds antigravity/ and antigravity-cli/ (default:
~/.gemini). Nothing is deleted, created or written: the board modules are imported against a throwaway data folder
that is removed on exit.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import stat
import sys
import tempfile
import time
from typing import Any

HERE = pathlib.Path(__file__).resolve().parent.parent
GEMINI_SUBDIRS = ("antigravity", "antigravity-cli")
LOG_NAME = "housekeeping.jsonl"
LOG_TAIL_BYTES = 2 * 1024 * 1024
GB = 1024 ** 3


def human(n: float) -> str:
    val = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024 or unit == "TB":
            return f"{val:.0f} {unit}" if unit == "B" else f"{val:.1f} {unit}"
        val /= 1024
    return f"{val:.1f} TB"


def _is_link(path: str) -> bool:
    """A symlink, a Windows directory junction or any other reparse point (never followed; unreadable counts as a link)."""
    try:
        st = os.lstat(path)
    except OSError:
        return True
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def folder_footprint(root: pathlib.Path) -> dict[str, Any]:
    """Bytes and file count under root without following links; zeroed when root does not exist."""
    out: dict[str, Any] = {"path": str(root), "exists": root.is_dir(), "bytes": 0, "files": 0}
    if not out["exists"]:
        return out
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if not _is_link(os.path.join(dirpath, d))]
        for name in filenames:
            p = os.path.join(dirpath, name)
            try:
                if _is_link(p):
                    continue
                out["bytes"] += os.stat(p).st_size
                out["files"] += 1
            except OSError:
                continue
    return out


def gemini_report(gemini_dir: pathlib.Path) -> dict[str, Any]:
    parts = {name: folder_footprint(gemini_dir / name) for name in GEMINI_SUBDIRS}
    return {"dir": str(gemini_dir), "folders": parts,
            "totalBytes": sum(p["bytes"] for p in parts.values()), "totalFiles": sum(p["files"] for p in parts.values())}


def classify(free: int, total: int) -> str:
    """Pressure level of one volume under the board's storage policy (ok, warn, critical)."""
    from board import storage
    return storage._pressure_level(free, total, storage.storage_policy())


def disk_report(data: pathlib.Path) -> dict[str, Any]:
    from board import storage
    snap = storage.disk_pressure([data], policy=storage.storage_policy())
    return {"level": snap["level"], "minFreeBytes": snap["minFreeBytes"], "minFreeGb": snap["minFreeGb"],
            "minFreePct": snap["minFreePct"], "volumes": snap["volumes"], "thresholds": snap["thresholds"]}


def memory_report() -> dict[str, Any]:
    from board import hostmem
    mem = hostmem.memory()
    if not mem:
        return {"readable": False, "totalBytes": None, "availableBytes": None, "availableMb": None,
                "workers": hostmem.default_workers(None), "gbPerWorker": hostmem.GB_PER_WORKER}
    total, avail = mem
    return {"readable": True, "totalBytes": total, "availableBytes": avail, "availableMb": avail // (1024 * 1024),
            "availablePct": round(avail * 100.0 / total, 1) if total else None,
            "workers": hostmem.default_workers(total), "gbPerWorker": hostmem.GB_PER_WORKER}


def housekeeping_report(data: pathlib.Path) -> dict[str, Any]:
    """Last run per the tail of housekeeping.jsonl: when, which jobs, bytes reclaimed, kernel/pool metrics."""
    f = data / LOG_NAME
    out: dict[str, Any] = {"file": str(f), "found": False, "lastRunAt": None, "jobs": [], "bytesReclaimed": 0,
                           "nonPagedPoolBytes": None, "uptimeS": None, "poolNote": None}
    try:
        with open(f, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - LOG_TAIL_BYTES))
            text = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return out
    entries: list[dict[str, Any]] = []
    for line in text.splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict):
            entries.append(e)
    runs = [e for e in entries if e.get("run") and e.get("job")]
    out["found"] = bool(entries)
    if not runs:
        return out
    last = max((str(e.get("at") or "") for e in runs), default="")
    out["lastRunAt"] = last or None
    day = last[:10]
    batch = [e for e in entries if str(e.get("at") or "").startswith(day)] if day else runs
    out["jobs"] = sorted({str(e["job"]) for e in batch if e.get("run")})
    out["bytesReclaimed"] = sum(int((e.get("action") or {}).get("freedBytes") or e.get("freedBytes") or 0)
                                for e in batch if not e.get("dry"))
    out["errors"] = [f"{e['job']}: {e['error']}" for e in batch if e.get("run") and e.get("error")]
    for e in reversed(entries):
        m = e.get("measured")
        if isinstance(m, dict) and "nonPagedPoolBytes" in m:
            out["nonPagedPoolBytes"] = m.get("nonPagedPoolBytes")
            out["uptimeS"] = m.get("uptimeS")
            break
    for e in reversed(entries):
        if e.get("job") == "kernel-memory" and e.get("note"):
            out["poolNote"] = str(e["note"])[:300]
            break
    return out


def build(data: pathlib.Path, gemini_dir: pathlib.Path) -> dict[str, Any]:
    return {"generatedAt": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "readOnly": True,
            "disk": disk_report(data), "gemini": gemini_report(gemini_dir), "memory": memory_report(),
            "housekeeping": housekeeping_report(data)}


def render(rep: dict[str, Any]) -> str:
    d, g, m, h = rep["disk"], rep["gemini"], rep["memory"], rep["housekeeping"]
    lines = [f"Disk: {d['level'].upper()} - {human(d['minFreeBytes'])} free ({d['minFreePct']:.1f}%)"]
    for v in d["volumes"]:
        lines.append(f"  {v['path']}: {human(v['freeBytes'])} of {human(v['totalBytes'])} free, {v['level']}")
    lines.append(f"Gemini: {human(g['totalBytes'])} in {g['totalFiles']} file(s)")
    for name, p in g["folders"].items():
        lines.append(f"  {name}: " + (f"{human(p['bytes'])}, {p['files']} file(s)" if p["exists"] else "not present"))
    if m["readable"]:
        lines.append(f"Memory: {human(m['availableBytes'])} available of {human(m['totalBytes'])}; "
                     f"safe workers: {m['workers']} (1 per {m['gbPerWorker']} GB)")
    else:
        lines.append(f"Memory: unreadable on this host; workers default {m['workers']}")
    if h["lastRunAt"]:
        lines.append(f"Housekeeping: last run {h['lastRunAt']}; jobs {', '.join(h['jobs']) or 'none'}; "
                     f"{human(h['bytesReclaimed'])} reclaimed")
        if h["nonPagedPoolBytes"] is not None:
            up = f", up {h['uptimeS'] / 3600:.1f} h" if h["uptimeS"] is not None else ""
            lines.append(f"  kernel non-paged pool: {human(h['nonPagedPoolBytes'])}{up}")
        for err in h.get("errors") or []:
            lines.append(f"  error: {err}")
    else:
        lines.append("Housekeeping: no run recorded" + ("" if h["found"] else f" ({LOG_NAME} not found)"))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only board health report.")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--data", default=os.environ.get("BOARD_DATA") or str(HERE / "data"))
    ap.add_argument("--gemini-dir", default=str(pathlib.Path.home() / ".gemini"))
    args = ap.parse_args(argv)
    data, gemini = pathlib.Path(args.data).resolve(), pathlib.Path(args.gemini_dir)
    scratch = pathlib.Path(tempfile.mkdtemp(prefix="health-report-"))
    try:
        # the board modules make their data folder on import: point them at a throwaway one, never at --data
        os.environ["BOARD_DATA"] = str(scratch / "data")
        os.environ["BOARD_SELF_UPDATE"] = "0"
        os.environ["BOARD_CLEANUP"] = "0"
        sys.path.insert(0, str(HERE))
        rep = build(data, gemini)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    print(json.dumps(rep, indent=2) if args.json else render(rep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
