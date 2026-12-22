"""Concise restart, self-update, and restart-when-idle lifecycle milestones stored in board.db.

Writes bounded scalar milestone events into the existing immutable `audit_events` table via
`SqliteBoardStore.event(...)` — never raw stdout, stack traces, or streaming logs. Also provides a
fast CLI (`python -I -m board.lifecycle`) for `scripts/restart-when-idle.ps1` to query `board.db`
and record milestones without reading obsolete `state.json`.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import pathlib
import sys
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
    from board.db import SqliteBoardStore
else:
    from .db import SqliteBoardStore

PREFIX = "lifecycle."
MAX_STRING_LEN = 240
MAX_FIELDS = 16


def _compact_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        collapsed = " ".join(value.split())
        return collapsed[:MAX_STRING_LEN]
    if isinstance(value, (list, tuple)):
        return [_compact_value(x) for x in list(value)[:12]]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in list(value.items())[:8]:
            out[str(k)[:48]] = _compact_value(v)
        return out
    return str(value)[:MAX_STRING_LEN]


def compact_details(details: dict[str, Any] | None) -> dict[str, Any]:
    """Keep only concise, bounded milestone metadata (never noisy raw logs)."""
    if not isinstance(details, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in details.items():
        if v is None or v == "":
            continue
        key = str(k).strip()[:48]
        if not key:
            continue
        out[key] = _compact_value(v)
        if len(out) >= MAX_FIELDS:
            break
    return out


def db_path_for(data_dir: pathlib.Path | None = None) -> pathlib.Path:
    if data_dir is not None:
        return pathlib.Path(data_dir) / "board.db"
    from . import config
    return config.STATE_FILE.with_name("board.db")


def _store_for(data_dir: pathlib.Path | None = None) -> SqliteBoardStore:
    if data_dir is None:
        from . import store
        repo = store.board_store()
        if isinstance(repo, SqliteBoardStore):
            return repo
    return SqliteBoardStore(db_path_for(data_dir))


def record(
    event: str,
    *,
    principal: str = "board:lifecycle",
    details: dict[str, Any] | None = None,
    correlation: str = "",
    cause: str = "",
    data_dir: pathlib.Path | None = None,
) -> dict[str, Any] | None:
    """Persist one concise lifecycle milestone into board.db's audit_events table. Never raises."""
    if os.environ.get("BOARD_CANARY") == "1" and data_dir is None:
        return None
    name = event.strip().lstrip(".")
    if not name:
        return None
    kind = name if name.startswith(PREFIX) else PREFIX + name
    payload = compact_details(details)
    try:
        repository = _store_for(data_dir)
        return repository.event(
            "BOARD",
            principal or "board:lifecycle",
            kind,
            correlation or name,
            cause or "",
            payload,
        )
    except Exception as exc:
        print(f"lifecycle log ({kind}): {type(exc).__name__}: {exc}", flush=True)
        return None


def recent(
    *,
    limit: int = 50,
    kind_prefix: str = PREFIX,
    data_dir: pathlib.Path | None = None,
) -> list[dict[str, Any]]:
    """Return recent concise lifecycle milestones from board.db (newest first)."""
    if data_dir is not None:
        path = db_path_for(data_dir)
        if not path.is_file():
            return []
        repository = SqliteBoardStore(path)
    else:
        path = db_path_for(None)
        if not path.is_file():
            return []
        repository = _store_for(None)
    return repository.list_audit_events(kind_prefix=kind_prefix, thread_id="BOARD", limit=limit)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        h = k32.OpenProcess(0x1000, False, int(pid))
        if not h:
            return bool(ctypes.GetLastError() == 5)  # type: ignore[attr-defined]
        try:
            code = ctypes.c_ulong()
            return bool(code.value == 259) if k32.GetExitCodeProcess(h, ctypes.byref(code)) else True
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _load_state_for_check(data_dir: pathlib.Path) -> dict[str, Any] | None:
    db = data_dir / "board.db"
    if db.is_file():
        try:
            return SqliteBoardStore(db).read_state()
        except (OSError, ValueError):
            return None
    legacy = data_dir / "state.json"
    if legacy.is_file():
        try:
            state = json.loads(legacy.read_text(encoding="utf-8"))
            if isinstance(state, dict):
                return state
        except (OSError, ValueError):
            pass
    return None


def inspect_idle(data_dir: pathlib.Path) -> dict[str, Any]:
    """Read board.db (falling back to legacy state.json) and report live running threads and restart blockers."""
    state = _load_state_for_check(data_dir)
    if not isinstance(state, dict) or not isinstance(state.get("threads"), dict):
        return {"ok": False, "idle": False, "can_safe_restart": False, "running": 0, "busy": [], "blockers": ["state unreadable"]}
    perms = state.get("permissions") or []
    on_card = {
        str(p.get("thread"))
        for p in perms
        if isinstance(p, dict) and p.get("state") == "waiting" and p.get("thread")
    }
    deciding_cards = [
        str(p.get("thread") or "")
        for p in perms
        if isinstance(p, dict) and p.get("state") == "deciding"
    ]
    busy: list[str] = []
    permission_waiting: list[str] = []
    blockers: list[str] = []
    for tid, t in state["threads"].items():
        if not isinstance(t, dict):
            continue
        lane = t.get("intakeLane")
        if isinstance(lane, dict) and lane.get("cur"):
            blockers.append(f"intake:{tid}")
        if t.get("deciding"):
            blockers.append(f"deciding:{tid}")
        if t.get("run") != "running":
            continue
        pid = t.get("pid")
        if not isinstance(pid, int) or pid <= 0:
            busy.append(str(tid))
            blockers.append(f"pidless:{tid}")
            continue
        if _pid_alive(pid):
            busy.append(str(tid))
            if str(tid) in on_card:
                permission_waiting.append(str(tid))
    if deciding_cards:
        blockers.append(f"deciding-cards:{len(deciding_cards)}")
    return {
        "ok": True,
        "idle": not busy and not blockers,
        "can_safe_restart": len(blockers) == 0,
        "running": len(busy),
        "busy": sorted(busy),
        "permission_waiting": sorted(permission_waiting),
        "blockers": blockers,
    }


def _parse_kv(items: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for raw in items:
        if "=" not in raw:
            continue
        k, v = raw.split("=", 1)
        k = k.strip()
        if not k:
            continue
        val: Any = v
        if v.isdigit():
            val = int(v)
        elif v.lower() in ("true", "false"):
            val = v.lower() == "true"
        out[k] = val
    return out


def request_restart(port: int, timeout_s: float = 10.0) -> dict[str, Any]:
    """Request a graceful server restart over loopback via GET / (cookie) + POST /api/restart."""
    origin = f"http://127.0.0.1:{int(port)}"
    conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout_s)
    try:
        conn.request("GET", "/")
        with conn.getresponse() as resp:
            resp.read()
            cookie = (resp.getheader("Set-Cookie") or "").split(";")[0]
            if not cookie:
                return {"ok": False, "error": f"GET / returned {resp.status} without session cookie"}
    except (OSError, http.client.HTTPException) as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        conn.close()

    conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout_s)
    try:
        conn.request(
            "POST",
            "/api/restart",
            body=b"{}",
            headers={
                "Cookie": cookie,
                "Origin": origin,
                "Content-Type": "application/json",
            },
        )
        with conn.getresponse() as resp:
            body = resp.read().decode("utf-8", errors="replace")
            if resp.status == 200:
                return {"ok": True, "status": resp.status}
            return {"ok": False, "status": resp.status, "error": body[:200]}
    except (OSError, http.client.HTTPException) as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Board SQLite lifecycle milestone helper")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_rec = sub.add_parser("record", help="Record a concise lifecycle milestone in board.db")
    p_rec.add_argument("--data", required=True, help="Board data directory containing board.db")
    p_rec.add_argument("--event", required=True, help="Milestone event name (e.g. restart_when_idle.restarted)")
    p_rec.add_argument("--principal", default="script:restart-when-idle", help="Actor principal id")
    p_rec.add_argument("--reason", default="", help="Concise human-readable reason")
    p_rec.add_argument("--detail", action="append", default=[], help="Extra key=value metadata (repeatable)")

    p_chk = sub.add_parser("check-idle", help="Inspect board.db for live runs and safe-restart blockers")
    p_chk.add_argument("--data", required=True, help="Board data directory containing board.db")

    p_lst = sub.add_parser("recent", help="List recent lifecycle milestones from board.db")
    p_lst.add_argument("--data", required=True, help="Board data directory containing board.db")
    p_lst.add_argument("--limit", type=int, default=20)
    p_lst.add_argument("--prefix", default=PREFIX)

    p_rst = sub.add_parser("request-restart", help="Request graceful /api/restart on local Board port")
    p_rst.add_argument("--port", type=int, default=7820)
    p_rst.add_argument("--timeout", type=float, default=10.0)

    args = parser.parse_args(argv)
    if args.cmd == "request-restart":
        res = request_restart(args.port, timeout_s=args.timeout)
        print(json.dumps(res))
        return 0 if res.get("ok") else 1
    data_dir = pathlib.Path(args.data)
    if args.cmd == "record":
        details = _parse_kv(args.detail)
        if args.reason:
            details["reason"] = args.reason
        ev = record(args.event, principal=args.principal, details=details, data_dir=data_dir)
        print(json.dumps({"ok": ev is not None, "event_id": (ev or {}).get("event_id", "")}))
        return 0 if ev is not None else 1
    if args.cmd == "check-idle":
        info = inspect_idle(data_dir)
        print(json.dumps(info))
        return 0 if info.get("ok") else 1
    if args.cmd == "recent":
        print(json.dumps(recent(limit=args.limit, kind_prefix=args.prefix, data_dir=data_dir), indent=2))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
