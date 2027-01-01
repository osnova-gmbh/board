"""Local and VPS experiment fleet launcher (distinct from board/fleet.py VPS machine registry).

Starts isolated Board processes on throwaway ports (default 7900-7999 locally; 7840-7849 reserved on VPSs)
with BOARD_FLEET_MODE=1, BOARD_NO_FAILOVER=1, BOARD_SELF_UPDATE=0, BOARD_NO_BROWSER=1, fixture_agent and
fake_gh defaults, and a PID-only fleet.json registry so `down` stops only instances it launched.
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import http.client
import http.cookies
import json
import os
import pathlib
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from typing import Any

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

from .. import compaction, db, peers
from ..core import config

DEFAULT_PORT_START = 7900
DEFAULT_PORT_END = 7999
VPS_EXP_PORT_START = 7840
VPS_EXP_PORT_END = 7849
# Ports of the real Main and Staging boards: an experiment must never bind or be pointed at them.
PRODUCTION_PORTS = frozenset({7820, 7821})
_PRODUCTION_DATA_NAMES = frozenset({"board-data"})
_COMPACTION_ENV_KEYS = (
    "BOARD_COMPACTION_MODE",
    "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
    "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE",
    "DISABLE_AUTO_COMPACT",
    "DISABLE_COMPACT",
)
# Parent agent session vars that must never leak into launched fleet boards before arm knobs are applied.
_SCRUB_ENV_PREFIXES = (
    "CLAUDE",
    "CLAUDECODE",
    "ANTHROPIC_SESSION",
    "CODEX_",
    "AGY_",
    # Every inherited BOARD_* variable (BOARD_PI_GATE, BOARD_RUN_THREAD, BOARD_FIXTURE_AGENT_CMD, ...): a fleet board
    # gets only the BOARD_* values _build_env sets explicitly below, plus the safe allowlist.
    "BOARD_",
)
# Inherited BOARD_* variables a fleet board may keep: they only tune the test harness, never authority or engines.
_KEEP_BOARD_ENV = frozenset({"BOARD_TEST_WORKERS"})
_SCRUB_ENV_EXACT = frozenset(
    {
        "BOARD_SESSION",
        "BOARD_SESSION_FILE",
        "BOARD_AGENT_RUN",
        *(k.upper() for k in config.INHERITED_AGENT_ENV),
    }
)
_FIXTURE_ENGINE = "fixture-agent"
_RELAY_HEADER = "X-Board-Relay"
_REGISTRY_THREAD_LOCKS: dict[str, threading.Lock] = {}
_REGISTRY_THREAD_LOCKS_GUARD = threading.Lock()


class ExpFleetError(RuntimeError):
    """Raised when experiment fleet operations fail."""


def default_home(name: str) -> pathlib.Path:
    """Scratch location for experiment state, outside any board checkout and its data folder."""
    import tempfile
    return pathlib.Path(tempfile.gettempdir()) / "board-experiments" / name


def reject_production_data(path: pathlib.Path, repo_root: pathlib.Path) -> pathlib.Path:
    """Return the resolved path, or raise when it is a production board-data folder or inside the checkout's data/."""
    resolved = pathlib.Path(path).expanduser().resolve()
    root = pathlib.Path(repo_root).resolve()
    prod = root / "data"
    if resolved == prod or resolved.is_relative_to(prod) or any(
        part in _PRODUCTION_DATA_NAMES for part in resolved.parts
    ):
        raise ExpFleetError(f"refusing production data folder for an experiment: {resolved}")
    return resolved


def _registry_path(fleet_home: pathlib.Path) -> pathlib.Path:
    return fleet_home / "fleet.json"


def _thread_lock_for(lock_path: pathlib.Path) -> threading.Lock:
    key = str(lock_path.resolve())
    with _REGISTRY_THREAD_LOCKS_GUARD:
        lock = _REGISTRY_THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _REGISTRY_THREAD_LOCKS[key] = lock
        return lock


@contextlib.contextmanager
def _registry_lock(fleet_home: pathlib.Path, *, timeout_s: float = 60.0) -> Iterator[None]:
    """Cross-process and cross-thread exclusive lock over fleet.json.lock."""
    fleet_home.mkdir(parents=True, exist_ok=True)
    lock_path = fleet_home / "fleet.json.lock"
    tlock = _thread_lock_for(lock_path)
    with tlock:
        fh = lock_path.open("a+b")
        locked = False
        try:
            deadline = time.monotonic() + timeout_s
            if sys.platform == "win32":
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(b"\0")
                    fh.flush()
                while True:
                    fh.seek(0)
                    try:
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise ExpFleetError(f"timed out acquiring fleet lock {lock_path}") from None
                        time.sleep(0.05)
            else:
                while True:
                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        locked = True
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise ExpFleetError(f"timed out acquiring fleet lock {lock_path}") from None
                        time.sleep(0.05)
            yield
        finally:
            if locked:
                try:
                    if sys.platform == "win32":
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            fh.close()


def load_registry(fleet_home: pathlib.Path) -> dict[str, Any]:
    path = _registry_path(fleet_home)
    if not path.is_file():
        return {"boards": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and isinstance(data.get("boards"), dict) else {"boards": {}}
    except (OSError, ValueError):
        return {"boards": {}}


def save_registry(fleet_home: pathlib.Path, reg: dict[str, Any]) -> None:
    fleet_home.mkdir(parents=True, exist_ok=True)
    path = _registry_path(fleet_home)
    tmp = fleet_home / f"fleet.json.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        tmp.write_text(json.dumps(reg, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if sys.platform != "win32" or attempt == 4:
                    raise
                time.sleep(0.02)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def allocate_port(
    used: set[int],
    *,
    start: int = DEFAULT_PORT_START,
    end: int = DEFAULT_PORT_END,
) -> int:
    clash = sorted(p for p in PRODUCTION_PORTS if start <= p <= end)
    if clash:
        raise ExpFleetError(f"port range {start}-{end} includes production board port {clash[0]}")
    for port in range(start, end + 1):
        if port in used:
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
        return port
    raise ExpFleetError(f"no free port available in {start}-{end}")


def _make_fake_gh_bin(bin_dir: pathlib.Path, repo_root: pathlib.Path, state_file: pathlib.Path, log_file: pathlib.Path) -> dict[str, str]:
    """Install a real-subprocess fake `gh` shim onto an isolated bin directory."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    if not state_file.exists():
        state_file.write_text(
            json.dumps(
                {
                    "default": "main",
                    "pr": {"number": 1, "state": "OPEN", "headRefOid": "0" * 40, "statusCheckRollup": [], "comments": []},
                    "responses": [],
                }
            ),
            encoding="utf-8",
        )
    fake_gh = repo_root / "tests" / "fixtures" / "fake_gh.py"
    if not fake_gh.is_file():
        raise ExpFleetError(f"fake_gh.py not found at {fake_gh}")
    py = sys.executable
    if os.name == "nt":
        shim = bin_dir / "gh.cmd"
        shim.write_text(f'@echo off\r\n"{py}" -I "{fake_gh}" %*\r\n', encoding="utf-8")
    else:
        shim = bin_dir / "gh"
        shim.write_text(f'#!/bin/sh\nexec "{py}" -I "{fake_gh}" "$@"\n', encoding="utf-8")
        shim.chmod(0o755)
    return {
        "FAKE_GH_STATE": str(state_file),
        "FAKE_GH_LOG": str(log_file),
        "PATH": str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
    }


def _arm_settings(
    base: dict[str, Any],
    overlay: dict[str, Any],
    *,
    use_fixture: bool,
    exp_id: str = "",
    arm_name: str = "",
) -> dict[str, Any]:
    merged = json.loads(json.dumps(base))
    for k, v in overlay.items():
        if k in ("compaction", "claude_routing", "models", "effort", "fixture_agent", "failover_disabled"):
            merged[k] = json.loads(json.dumps(v))
    if isinstance(merged.get("compaction"), dict) and arm_name:
        merged["compaction"].setdefault("experiment_arm", f"{exp_id}:{arm_name}" if exp_id else arm_name)
    if use_fixture:
        merged["agents"] = _FIXTURE_ENGINE
        merged["default_where"] = "local"
        merged["continuity"] = {"enabled": False}
        if not isinstance(merged.get("fixture_agent"), dict):
            merged["fixture_agent"] = {}
        fx = merged["fixture_agent"]
        if isinstance(fx, dict):
            fx.pop("cmd", None)
            fx.pop("command", None)
            fx["enabled"] = True
            fx.setdefault("decider_mode", "stub")
            fx.setdefault("decision", "auto")
    return merged


def _build_env(
    *,
    name: str,
    exp_id: str,
    arm: str,
    port: int,
    data_dir: pathlib.Path,
    settings_file: pathlib.Path,
    policy_file: pathlib.Path,
    authority_file: pathlib.Path,
    use_fixture: bool,
    fake_gh_env: dict[str, str],
    arm_cfg: dict[str, Any],
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    raw_env = os.environ if base_env is None else base_env
    # Scrub parent agent session vars (CLAUDE*, CLAUDECODE*, ANTHROPIC_SESSION*, CODEX_*, AGY_*)
    # before re-applying explicit Board and arm experiment knobs.
    env: dict[str, str] = {}
    for key, val in raw_env.items():
        upper = key.upper()
        if upper in _KEEP_BOARD_ENV:
            env[key] = val
            continue
        if upper in _SCRUB_ENV_EXACT or upper.startswith(_SCRUB_ENV_PREFIXES):
            continue
        env[key] = val
    env.update(
        {
            "BOARD_DATA": str(data_dir),
            "BOARD_PORT": str(port),
            "BOARD_NAME": name,
            "BOARD_EXP_ID": exp_id,
            "BOARD_EXP_ARM": arm,
            "BOARD_SETTINGS": str(settings_file),
            "BOARD_POLICY": str(policy_file),
            "BOARD_AUTHORITY": str(authority_file),
            "BOARD_DOTENV": "0",
            "BOARD_NO_BROWSER": "1",
            "BOARD_SELF_UPDATE": "0",
            "BOARD_CLEANUP": "0",
            "BOARD_HOUSEKEEPING": "0",
            "BOARD_FLEET_MODE": "1",
            "BOARD_NO_FAILOVER": "1",
            "BOARD_FIXTURE_AGENT": "1" if use_fixture else "0",
        }
    )
    if use_fixture:
        # An inherited fixture-command override could point the "fixture" agent at a real engine CLI: never inherit it.
        env.pop("BOARD_FIXTURE_AGENT_CMD", None)
        env.setdefault("BOARD_FIXTURE_DECIDER_MODE", "stub")
        env.setdefault("BOARD_FIXTURE_TURNS", "1")
        # Fail closed on non-fixture engine CLIs inside fixture-only fleet boards.
        env["BOARD_CLAUDE"] = str(data_dir / ".fixture-only-blocks-claude.cmd")
        env["BOARD_PI"] = str(data_dir / ".fixture-only-blocks-pi.cmd")
        env["BOARD_AGY"] = str(data_dir / ".fixture-only-blocks-agy.cmd")
        env["BOARD_CODEX_CLOUD"] = str(data_dir / ".fixture-only-blocks-codex-cloud.cmd")
        env["BOARD_AUTO_PROVISION_CODEX_CLOUD"] = "0"
    # An arm without compaction must not inherit the parent's compaction knobs (E-002/AA-001 would silently differ).
    for key in _COMPACTION_ENV_KEYS:
        env.pop(key, None)
    comp = arm_cfg.get("compaction")
    if isinstance(comp, str) and comp.strip():
        comp_raw: dict[str, Any] = {"mode": comp.strip().lower()}
    elif isinstance(comp, dict):
        comp_raw = dict(comp)
    else:
        comp_raw = {}
    if comp_raw:
        comp_raw.setdefault("experiment_arm", f"{exp_id}:{arm}" if exp_id else arm)
        comp_cfg = compaction.settings(raw_settings=comp_raw)
        env["BOARD_COMPACTION_MODE"] = comp_cfg.mode
        env.pop("CLAUDE_CODE_AUTO_COMPACT_WINDOW", None)
        env.update(compaction.claude_env(cfg=comp_cfg))
    env.update(fake_gh_env)
    return env


def _wait_health(port: int, *, timeout_s: float = 25.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    last_err = ""
    while time.monotonic() < deadline:
        conn: http.client.HTTPConnection | None = None
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            conn.request("GET", "/api/health")
            resp = conn.getresponse()
            body = json.loads(resp.read(65536).decode("utf-8"))
            if isinstance(body, dict) and body.get("ok") is True:
                return body
        except (OSError, ValueError, http.client.HTTPException) as exc:
            last_err = type(exc).__name__
        finally:
            if conn is not None:
                conn.close()
        time.sleep(0.25)
    raise ExpFleetError(f"board on port {port} did not become healthy within {timeout_s}s ({last_err})")


def _create_worktree(repo_root: pathlib.Path, wt_dir: pathlib.Path, sha: str) -> None:
    if wt_dir.exists():
        return
    wt_dir.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", *config.GIT_SAFE, "-C", str(repo_root), "worktree", "add", "--detach", str(wt_dir), sha],
        check=True,
        capture_output=True,
        text=True,
    )


_SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def _safe_component(value: str, what: str) -> str:
    """A name used as one directory under the fleet home: letters, digits, '_', '.', '-'; no separator, no '..'."""
    if not isinstance(value, str) or not _SAFE_COMPONENT.match(value) or ".." in value:
        raise ExpFleetError(f"{what} {value!r} is not a safe name (use letters, digits, '_', '.', '-')")
    return value


def _contained(path: pathlib.Path, root: pathlib.Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return path.resolve() != root.resolve()


def _remove_worktree(repo_root: pathlib.Path, wt_dir: pathlib.Path, fleet_home: pathlib.Path) -> None:
    # Only ever remove a fleet-made worktree: <fleet_home>/<exp>/<arm>-<n>/worktree, never a path a registry names elsewhere.
    if wt_dir.name != "worktree" or not _contained(wt_dir, fleet_home):
        return
    if not wt_dir.exists():
        return
    subprocess.run(
        ["git", *config.GIT_SAFE, "-C", str(repo_root), "worktree", "remove", "--force", str(wt_dir)],
        check=False,
        capture_output=True,
        text=True,
    )
    if wt_dir.exists():
        shutil.rmtree(wt_dir, ignore_errors=True)


def _entry_active(entry: dict[str, Any]) -> bool:
    if entry.get("reserved"):
        return _pid_alive(int(entry.get("reserved_pid") or 0))
    return _pid_alive(int(entry.get("pid") or 0))


def up(
    *,
    exp_id: str,
    arms: dict[str, dict[str, Any]],
    fleet_home: pathlib.Path,
    repo_root: pathlib.Path,
    base_sha: str = "",
    copies: int = 1,
    use_fixture: bool = True,
    use_fake_gh: bool = True,
    use_worktree: bool = False,
    port_start: int = DEFAULT_PORT_START,
    port_end: int = DEFAULT_PORT_END,
    base_settings: dict[str, Any] | None = None,
    wait_ready: bool = True,
) -> list[dict[str, Any]]:
    """Launch isolated Board instances for each arm and record them in fleet.json."""
    if copies < 1:
        raise ExpFleetError(f"copies must be >= 1 (got {copies})")
    _safe_component(exp_id, "experiment id")
    for arm_name in arms:
        _safe_component(arm_name, "arm name")
    # Every launch owns its reserved slots by this id: rollback and publishing touch only entries that still carry it.
    reservation = uuid.uuid4().hex

    plan: list[tuple[str, str, dict[str, Any], int, int]] = []
    with _registry_lock(fleet_home):
        reg = load_registry(fleet_home)
        stale = [n for n, b in reg["boards"].items() if b.get("reserved") and not _entry_active(b)]
        for n in stale:
            reg["boards"].pop(n, None)
        used_ports = {int(b["port"]) for b in reg["boards"].values() if b.get("port")}
        for arm_name, arm_cfg in arms.items():
            for idx in range(copies):
                name = f"{exp_id}-{arm_name}-{idx}"
                existing = reg["boards"].get(name)
                if existing and _entry_active(existing):
                    raise ExpFleetError(f"board {name!r} is already running")
                port = allocate_port(used_ports, start=port_start, end=port_end)
                used_ports.add(port)
                plan.append((arm_name, name, arm_cfg, idx, port))
        now = time.time()
        for arm_name, name, _arm_cfg, _idx, port in plan:
            reg["boards"][name] = {
                "name": name,
                "place": "local",
                "port": port,
                "pid": 0,
                "exp": exp_id,
                "arm": arm_name,
                "use_fixture": use_fixture,
                "reserved": True,
                "reserved_pid": os.getpid(),
                "reservation": reservation,
                "started": now,
            }
        save_registry(fleet_home, reg)

    reserved_names = [name for _arm_name, name, _arm_cfg, _idx, _port in plan]
    launched: list[dict[str, Any]] = []
    try:
        _launch_all(
            plan=plan, launched=launched, exp_id=exp_id, fleet_home=fleet_home,
            repo_root=repo_root, base_sha=base_sha, use_fixture=use_fixture, use_fake_gh=use_fake_gh,
            use_worktree=use_worktree, base_settings=base_settings, wait_ready=wait_ready, reservation=reservation,
        )
    except BaseException:
        # A later arm failed: stop the arms already started and clear reservations under the registry lock.
        _rollback(fleet_home, reserved_names, reservation)
        raise
    return launched


def _rollback(fleet_home: pathlib.Path, names: list[str], reservation: str) -> None:
    """Stop and drop the slots this launch still owns; a slot another launch has taken over since is left alone."""
    if not names:
        return
    with _registry_lock(fleet_home):
        reg = load_registry(fleet_home)
        to_stop = [reg["boards"][name] for name in names
                   if name in reg["boards"] and reg["boards"][name].get("reservation") == reservation]
    for entry in to_stop:
        _stop_entry(entry, fleet_home)
        wt, root = entry.get("worktree") or "", entry.get("repo_root") or ""
        if wt and root:
            _remove_worktree(pathlib.Path(root), pathlib.Path(wt), fleet_home)
    with _registry_lock(fleet_home):
        reg = load_registry(fleet_home)
        for name in names:
            cur = reg["boards"].get(name)
            if cur is not None and cur.get("reservation") == reservation:
                reg["boards"].pop(name, None)
        save_registry(fleet_home, reg)


def _launch_all(
    *,
    plan: list[tuple[str, str, dict[str, Any], int, int]],
    launched: list[dict[str, Any]],
    exp_id: str,
    fleet_home: pathlib.Path,
    repo_root: pathlib.Path,
    base_sha: str,
    use_fixture: bool,
    use_fake_gh: bool,
    use_worktree: bool,
    base_settings: dict[str, Any] | None,
    wait_ready: bool,
    reservation: str,
) -> None:
    for arm_name, name, arm_cfg, idx, port in plan:
        inst_dir = fleet_home / exp_id / f"{arm_name}-{idx}"
        if not _contained(inst_dir, fleet_home):
            raise ExpFleetError(f"instance directory {inst_dir} escapes the fleet home {fleet_home}")
        data_dir = inst_dir / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        board_cwd = repo_root
        wt_dir: pathlib.Path | None = None
        if use_worktree and base_sha:
            wt_dir = inst_dir / "worktree"
            _create_worktree(repo_root, wt_dir, base_sha)
            board_cwd = wt_dir
        settings_file = inst_dir / "board-settings.json"
        settings_file.write_text(
            json.dumps(
                _arm_settings(base_settings or {}, arm_cfg, use_fixture=use_fixture, exp_id=exp_id, arm_name=arm_name),
                indent=2,
            ),
            encoding="utf-8",
        )
        policy_file = inst_dir / "policy.json"
        policy_src = repo_root / "policy.example.json"
        if policy_src.is_file():
            shutil.copy2(policy_src, policy_file)
        else:
            policy_file.write_text("{}", encoding="utf-8")
        authority_file = inst_dir / "authority.md"
        auth_src = repo_root / "authority.example.md"
        if auth_src.is_file():
            shutil.copy2(auth_src, authority_file)
        else:
            authority_file.write_text("# Experiment fleet authority\n", encoding="utf-8")
        fake_gh_log = inst_dir / "fake_gh.log"
        fake_gh_env: dict[str, str] = {}
        if use_fake_gh:
            fake_gh_env = _make_fake_gh_bin(inst_dir / "bin", repo_root, inst_dir / "fake_gh_state.json", fake_gh_log)
        env = _build_env(
            name=name,
            exp_id=exp_id,
            arm=arm_name,
            port=port,
            data_dir=data_dir,
            settings_file=settings_file,
            policy_file=policy_file,
            authority_file=authority_file,
            use_fixture=use_fixture,
            fake_gh_env=fake_gh_env,
            arm_cfg=arm_cfg,
        )
        log_file = inst_dir / "board.log"
        log_fh = log_file.open("ab")
        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            kwargs["start_new_session"] = True  # own process group: down can stop the board and its children
        proc = subprocess.Popen(
            [sys.executable, "-I", str(board_cwd / "server.py")],
            cwd=str(board_cwd),
            env=env,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            **kwargs,
        )
        log_fh.close()
        entry: dict[str, Any] = {
            "name": name,
            "place": "local",
            "port": port,
            "pid": proc.pid,
            "data_dir": str(data_dir),
            "inst_dir": str(inst_dir),
            "fake_gh_log": str(fake_gh_log) if use_fake_gh else "",
            "board_log": str(log_file),
            "worktree": str(wt_dir) if wt_dir else "",
            "repo_root": str(repo_root),
            "commit": base_sha,
            "exp": exp_id,
            "arm": arm_name,
            "use_fixture": use_fixture,
            "started": time.time(),
            "identity": _pid_identity(proc.pid),
            "reservation": reservation,
        }
        with _registry_lock(fleet_home):
            reg = load_registry(fleet_home)
            cur = reg["boards"].get(name)
            owned = cur is not None and cur.get("reservation") == reservation
            if owned:
                reg["boards"][name] = entry
                save_registry(fleet_home, reg)
        if not owned:
            # The slot was cancelled or taken over by another launch while this board started: stop it, publish nothing.
            _stop_entry(entry, fleet_home)
            raise ExpFleetError(f"fleet slot {name!r} is no longer reserved by this launch (cancelled or replaced)")
        launched.append(entry)
        if wait_ready:
            health = _wait_health(port)
            entry["running_commit"] = str(health.get("running") or "")
            with _registry_lock(fleet_home):
                reg = load_registry(fleet_home)
                cur = reg["boards"].get(name)
                if cur is not None and cur.get("reservation") == reservation:
                    cur["running_commit"] = entry["running_commit"]
                    save_registry(fleet_home, reg)


def _proc_stat(pid: int) -> list[str] | None:
    """Fields of /proc/<pid>/stat after the command name (Linux only)."""
    try:
        raw = pathlib.Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return raw.rsplit(")", 1)[-1].split()


def _pid_identity(pid: int) -> str:
    """Start time of the process as board.peers.started reads it (Linux: clock ticks since boot, Windows: a FILETIME),
    so a recycled pid has a different one. Empty where it cannot be read: such a process is never signalled."""
    if pid <= 0:
        return ""
    got = peers.started(pid)
    return str(got) if got is not None else ""


def _same_process(entry: dict[str, Any]) -> bool:
    """True only when the recorded pid still belongs to the process the fleet launched: its start time was recorded at
    launch and reads the same now. An unrecorded or unreadable start time fails closed (nothing is signalled)."""
    want = str(entry.get("identity") or "")
    pid = int(entry.get("pid") or 0)
    return bool(want) and _pid_identity(pid) == want


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    stat = _proc_stat(pid)
    if stat is not None and stat and stat[0] == "Z":
        return False  # exited, not yet reaped
    if os.name == "nt":
        try:
            out = subprocess.check_output(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"], stderr=subprocess.DEVNULL, text=True, timeout=5
            )
            return str(pid) in out
        except (OSError, subprocess.SubprocessError):
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def status(fleet_home: pathlib.Path, *, exp_id: str = "") -> list[dict[str, Any]]:
    reg = load_registry(fleet_home)
    out: list[dict[str, Any]] = []
    for entry in sorted(reg["boards"].values(), key=lambda x: str(x.get("name") or "")):
        if exp_id and entry.get("exp") != exp_id:
            continue
        alive = _pid_alive(int(entry.get("pid") or 0))
        out.append({**entry, "alive": alive})
    return out


def _acquire_session_cookie(port: int, *, timeout_s: float = 5.0) -> str:
    """Acquire `board_session_<port>=<token>` via GET / cookie handoff, or '' when unavailable."""
    cookie_name = f"board_session_{port}"
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout_s)
    try:
        conn.request("GET", "/", headers={"Origin": f"http://127.0.0.1:{port}"})
        resp = conn.getresponse()
        resp.read(65536)
        jar: http.cookies.SimpleCookie = http.cookies.SimpleCookie()
        for hdr in resp.headers.get_all("Set-Cookie") or []:
            try:
                jar.load(hdr)
            except http.cookies.CookieError:
                continue
        if cookie_name in jar and jar[cookie_name].value:
            return f"{cookie_name}={jar[cookie_name].value}"
        return ""
    except (OSError, http.client.HTTPException):
        return ""
    finally:
        conn.close()


def _relay_auth_header(
    board_entry: dict[str, Any], method: str, path: str, body: bytes, *, via: str = "exp-fleet"
) -> str:
    """Sign an X-Board-Relay header using the board's runtime/relay-key when present, else ''."""
    data_dir = str(board_entry.get("data_dir") or "").strip()
    if not data_dir:
        return ""
    key_file = pathlib.Path(data_dir) / "runtime" / "relay-key"
    try:
        master = key_file.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if len(master) < 32:
        return ""
    drv = hmac.new(master.encode(), b"relay-driver:" + via.encode(), hashlib.sha256).hexdigest()
    stamp = str(int(time.time()))
    nonce = secrets.token_hex(8)
    payload = "\n".join(["v1", via, stamp, nonce, method.upper(), path, hashlib.sha256(body).hexdigest()]).encode()
    sig = hmac.new(drv.encode(), payload, hashlib.sha256).hexdigest()
    return f"v1.{via}.{stamp}.{nonce}.{sig}"


def _fixture_weakening(src: dict[str, Any]) -> str:
    """Why a payload (a brief or a settings change) would take a fixture-only board off the fixture agent, or ''."""
    eng = str(src.get("engine") or "").strip().lower()
    if eng and eng != _FIXTURE_ENGINE:
        return f"non-fixture engine {eng!r}"
    if src.get("cloud"):
        return "cloud execution"
    if "agents" in src and str(src.get("agents") or "").strip().lower() != _FIXTURE_ENGINE:
        return f"agents {src.get('agents')!r}"
    if "default_where" in src and str(src.get("default_where") or "").strip().lower() != "local":
        return f"default_where {src.get('default_where')!r}"
    cont = src.get("continuity")
    if "continuity" in src and not (isinstance(cont, dict) and cont.get("enabled") is False) and cont is not False:
        return "continuity (engine failover) enabled"
    if "fixture_agent" in src:
        fx = src.get("fixture_agent")
        if not isinstance(fx, dict) or fx.get("enabled") is False:
            return "a fixture_agent change that disables it"
        if any(str(fx.get(k) or "").strip() for k in ("cmd", "command")):
            return "a fixture_agent command override"
    return ""


def _check_fixture_payload(board_entry: dict[str, Any], payload: dict[str, Any]) -> None:
    """Enforce fixture-only execution when targeting a fixture-mode fleet board: briefs and settings changes alike
    (a POST /api/settings body is the settings themselves, so the same keys are checked at the top level)."""
    if not board_entry.get("use_fixture"):
        return
    sources: list[dict[str, Any]] = [payload]
    for key in ("brief", "settings"):
        nested = payload.get(key)
        if isinstance(nested, dict):
            sources.append(nested)
    for src in sources:
        why = _fixture_weakening(src)
        if why:
            raise ExpFleetError(f"fixture-only board {board_entry.get('name')!r} refuses {why}")


def _entry_data_dir(entry: dict[str, Any], fleet_home: pathlib.Path | None = None) -> pathlib.Path | None:
    """The entry's data folder when it is a fleet-made one, else None (never read a relay key or board.db elsewhere):
    not a production board-data folder, and inside the fleet home when that is known."""
    raw = str(entry.get("data_dir") or "").strip()
    if not raw:
        return None
    path = pathlib.Path(raw)
    try:
        resolved = path.resolve()
    except OSError:
        return None
    if any(part in _PRODUCTION_DATA_NAMES for part in resolved.parts):
        return None
    if fleet_home is not None and not _contained(resolved, fleet_home):
        return None
    return path


def _launched_board_port(board_entry: dict[str, Any]) -> int:
    """The loopback port of a board this fleet launched and that still runs as the same process; else refuse.

    A reserved slot (launch not finished), a stale entry (its server ended) or one whose pid now belongs to another
    process (no recorded start time, or a different one) is rejected, so a request never reaches whatever else may be
    listening on that port now."""
    name = board_entry.get("name")
    if board_entry.get("reserved"):
        raise ExpFleetError(f"fleet board {name!r} is still being launched (reserved): refusing to send")
    try:
        port = int(board_entry.get("port") or 0)
        pid = int(board_entry.get("pid") or 0)
    except (TypeError, ValueError):
        raise ExpFleetError(f"fleet board {name!r} has a malformed registry entry") from None
    if not 0 < port < 65536 or pid <= 0:
        raise ExpFleetError(f"fleet board {name!r} has no launched process and port")
    if port in PRODUCTION_PORTS:
        raise ExpFleetError(f"fleet board {name!r} names production port {port}: refusing to send")
    if not _pid_alive(pid):
        raise ExpFleetError(f"fleet board {name!r} is not running (stale entry, pid {pid})")
    if not _same_process(board_entry):
        raise ExpFleetError(f"fleet board {name!r}: pid {pid} is not the process the fleet launched (unverified)")
    return port


def _post_json(
    port: int, path: str, body_bytes: bytes, headers: dict[str, str], *, timeout_s: float
) -> tuple[int, str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout_s)
    try:
        conn.request("POST", path, body=body_bytes, headers=headers)
        resp = conn.getresponse()
        raw = resp.read(1024 * 1024).decode("utf-8", errors="replace")
        return resp.status, raw
    finally:
        conn.close()


def send_http(
    board_entry: dict[str, Any], path: str, payload: dict[str, Any], *, timeout_s: float = 15.0,
    fleet_home: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Send an authenticated JSON POST to a fleet board's loopback HTTP API."""
    _check_fixture_payload(board_entry, payload)
    port = _launched_board_port(board_entry)
    board_entry = {**board_entry, "data_dir": str(_entry_data_dir(board_entry, fleet_home) or "")}
    origin = f"http://127.0.0.1:{port}"
    body_bytes = json.dumps(payload).encode("utf-8")
    headers: dict[str, str] = {"Content-Type": "application/json", "Origin": origin}
    cookie = _acquire_session_cookie(port, timeout_s=min(timeout_s, 5.0))
    used_cookie = False
    if cookie:
        headers["Cookie"] = cookie
        used_cookie = True
    else:
        relay_hdr = _relay_auth_header(board_entry, "POST", path, body_bytes)
        if not relay_hdr:
            # Fail closed: never send an unauthenticated request to a fleet board.
            raise ExpFleetError(
                f"no session cookie or relay key for fleet board {board_entry.get('name')!r}: refusing to send {path}"
            )
        headers[_RELAY_HEADER] = relay_hdr
    status_code, raw = _post_json(port, path, body_bytes, headers, timeout_s=timeout_s)
    if status_code == 403 and used_cookie:
        relay_hdr = _relay_auth_header(board_entry, "POST", path, body_bytes)
        if relay_hdr:
            relay_headers = {"Content-Type": "application/json", "Origin": origin, _RELAY_HEADER: relay_hdr}
            status_code, raw = _post_json(port, path, body_bytes, relay_headers, timeout_s=timeout_s)
    if status_code >= 400:
        raise ExpFleetError(f"HTTP {status_code} from {path}: {raw[:300]}")
    data = json.loads(raw)
    return data if isinstance(data, dict) else {"raw": data}


def collect(fleet_home: pathlib.Path, exp_id: str, dest_dir: pathlib.Path) -> dict[str, Any]:
    """Copy each arm's ledgers (generations, usage, decisions, fake_gh log) into one archive directory."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    reg = load_registry(fleet_home)
    summary: dict[str, Any] = {"exp": exp_id, "collected_at": time.time(), "boards": {}}
    for name, entry in sorted(reg["boards"].items()):
        if entry.get("exp") != exp_id:
            continue
        data_dir = pathlib.Path(entry["data_dir"])
        arm_dest = dest_dir / name
        arm_dest.mkdir(parents=True, exist_ok=True)
        copied: list[str] = []
        for fname in ("generations.jsonl", "usage.jsonl", "decisions.jsonl", "experiments.jsonl", "state.json"):
            src = data_dir / fname
            if src.is_file():
                shutil.copy2(src, arm_dest / fname)
                copied.append(fname)
        gh_log = pathlib.Path(entry.get("fake_gh_log") or "")
        if gh_log.is_file():
            shutil.copy2(gh_log, arm_dest / "fake_gh.log")
            copied.append("fake_gh.log")
        summary["boards"][name] = {"arm": entry.get("arm"), "port": entry.get("port"), "files": copied}
    (dest_dir / "manifest.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def down(fleet_home: pathlib.Path, exp_id: str = "", *, remove_worktrees: bool = True) -> list[str]:
    """Stop only processes recorded in fleet.json and clean up their detached worktrees."""
    with _registry_lock(fleet_home):
        reg = load_registry(fleet_home)
        targets: dict[str, dict[str, Any]] = {
            name: dict(entry)
            for name, entry in reg["boards"].items()
            if not exp_id or entry.get("exp") == exp_id
        }
    stopped: list[str] = []
    for name, entry in targets.items():
        _stop_entry(entry, fleet_home)
        wt = entry.get("worktree") or ""
        root = entry.get("repo_root") or ""
        if remove_worktrees and wt and root:
            _remove_worktree(pathlib.Path(root), pathlib.Path(wt), fleet_home)
        stopped.append(name)
    with _registry_lock(fleet_home):
        reg = load_registry(fleet_home)
        for name, old_entry in targets.items():
            cur = reg["boards"].get(name)
            if cur is not None and cur.get("pid") == old_entry.get("pid") and cur.get("started") == old_entry.get("started"):
                reg["boards"].pop(name, None)
        ports = reg.get("remote_ports")
        if isinstance(ports, dict):
            for target in list(ports):
                if isinstance(ports[target], dict):
                    for eid in [e for e in ports[target] if not exp_id or e == exp_id]:
                        ports[target].pop(eid, None)
        save_registry(fleet_home, reg)
    return stopped


def _db_live_pids(entry: dict[str, Any], fleet_home: pathlib.Path | None = None) -> list[int]:
    """Read live runner/watcher PIDs persisted in an arm's board.db (threads and active runs)."""
    data_dir = _entry_data_dir(entry, fleet_home)
    if data_dir is None:
        return []
    db_path = data_dir / "board.db"
    if not db_path.is_file():
        return []
    found: list[int] = []
    seen: set[int] = set()
    my_pid = os.getpid()

    def _maybe_add(raw_pid: Any, raw_started: Any) -> None:
        if not isinstance(raw_pid, int) or isinstance(raw_pid, bool) or raw_pid <= 1 or raw_pid == my_pid or raw_pid in seen:
            return
        if not _pid_alive(raw_pid):
            return
        # Only a pid whose recorded start time matches the live process now is ours: a missing or unreadable start
        # time, or a different one (the number was recycled), is skipped rather than signalled.
        ident = _pid_identity(raw_pid)
        if raw_started in (None, "") or isinstance(raw_started, bool) or not ident or str(raw_started) != ident:
            return
        seen.add(raw_pid)
        found.append(raw_pid)

    for raw_pid, raw_started in db.SqliteBoardStore.read_recorded_pid_records(db_path):
        _maybe_add(raw_pid, raw_started)
    return found


def _process_table_posix() -> dict[int, tuple[int, int]]:
    """Map pid -> (ppid, pgid) for running processes on POSIX."""
    table: dict[int, tuple[int, int]] = {}
    proc_root = pathlib.Path("/proc")
    if proc_root.is_dir():
        try:
            entries = list(proc_root.iterdir())
        except OSError:
            entries = []
        for entry in entries:
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            stat = _proc_stat(pid)
            if not stat or len(stat) < 3:
                continue
            try:
                table[pid] = (int(stat[1]), int(stat[2]))
            except ValueError:
                continue
        if table:
            return table
    try:
        out = subprocess.check_output(["ps", "-eo", "pid=,ppid=,pgid="], stderr=subprocess.DEVNULL, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return table
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 3:
            try:
                table[int(parts[0])] = (int(parts[1]), int(parts[2]))
            except ValueError:
                continue
    return table


def _collect_descendants(roots: Iterable[int], table: dict[int, tuple[int, int]]) -> list[int]:
    """Return unique root PIDs and all their recursive descendants, excluding this process."""
    children: dict[int, list[int]] = {}
    for pid, (ppid, _pgid) in table.items():
        children.setdefault(ppid, []).append(pid)
    my_pid = os.getpid()
    seen: set[int] = set()
    queue: list[int] = []
    for r in roots:
        if r > 1 and r != my_pid and r not in seen:
            seen.add(r)
            queue.append(r)
    idx = 0
    while idx < len(queue):
        cur = queue[idx]
        idx += 1
        for child in children.get(cur, ()):
            if child > 1 and child != my_pid and child not in seen:
                seen.add(child)
                queue.append(child)
    return queue


def _signalable_group(
    pgid: int, pid_set: set[int], *, still_same: Callable[[int], bool], server_pgid: int, my_pgid: int
) -> bool:
    """May this process group be signalled? Only a group led by one of our verified, still-same targets, or the
    launched server's own group once that server has exited (its children may remain in it). Never this process's
    group, never a group whose live leader is unverified or foreign, never another group whose leader is gone."""
    if pgid <= 1 or pgid == my_pgid:
        return False
    if pgid in pid_set and still_same(pgid):
        return True
    return pgid == server_pgid and pgid > 0 and not _pid_alive(pgid)


def _stop_entry(entry: dict[str, Any], fleet_home: pathlib.Path | None = None) -> None:
    """Stop one launched board, its descendant tree/process groups, and any live PIDs in its board.db."""
    pid = int(entry.get("pid") or 0)
    server_alive = _pid_alive(pid)
    if server_alive and not _same_process(entry):
        return

    # 1. Ask the live server to stop all active runs before terminating it.
    if server_alive and entry.get("port"):
        try:
            resp = send_http(entry, "/api/stop-all", {"force": True}, timeout_s=5.0, fleet_home=fleet_home)
            if resp.get("stopped"):
                time.sleep(0.2)
        except (ExpFleetError, OSError, http.client.HTTPException, ValueError):
            pass

    # 2. Collect roots: live server.py + live runner/watcher PIDs recorded in this arm's board.db.
    roots: list[int] = []
    if _pid_alive(pid) and _same_process(entry):
        roots.append(pid)
    for db_pid in _db_live_pids(entry, fleet_home):
        if db_pid not in roots:
            roots.append(db_pid)
    if not roots:
        return

    if sys.platform == "win32":
        for target_pid in roots:
            subprocess.run(["taskkill", "/PID", str(target_pid), "/T", "/F"], check=False, capture_output=True)
        return

    # 3. On POSIX, snapshot all descendants and distinct PGIDs BEFORE killing server.py (avoids reparenting leaks).
    table = _process_table_posix()
    all_pids = _collect_descendants(roots, table)
    identities: dict[int, str] = {p: _pid_identity(p) for p in all_pids}
    my_pgid = os.getpgrp()
    # The launched server.py (verified above) leads its own process group: that group may still be signalled after the
    # server itself exited, to reach children it left in it. Any other group only while its verified leader lives.
    server_pgid = pid if pid in roots else 0

    def _group_ok(pgid: int, pid_set: set[int]) -> bool:
        return _signalable_group(pgid, pid_set, still_same=_still_same, server_pgid=server_pgid, my_pgid=my_pgid)

    def _safe_pgids(pids: list[int], proc_table: dict[int, tuple[int, int]]) -> set[int]:
        pid_set = set(pids)
        out: set[int] = set()
        for p in pids:
            pgid = proc_table[p][1] if p in proc_table else 0
            if pgid <= 0:
                try:
                    pgid = os.getpgid(p)
                except OSError:
                    continue
            if _group_ok(pgid, pid_set):
                out.add(pgid)
        return out

    def _still_same(p: int) -> bool:
        if not _pid_alive(p):
            return False
        want = identities.get(p, "")
        return bool(want) and _pid_identity(p) == want

    def _signal_targets(pids: list[int], pgids: set[int], sig: int) -> None:
        pid_set = set(pids)
        for pgid in pgids:
            if not _group_ok(pgid, pid_set):        # re-verified right before the signal: the leader may have changed
                continue
            try:
                os.killpg(pgid, sig)
            except OSError:
                pass
        for p in pids:
            if _still_same(p):
                try:
                    os.kill(p, sig)
                except OSError:
                    pass

    pgids = _safe_pgids(all_pids, table)
    _signal_targets(all_pids, pgids, signal.SIGTERM)

    deadline = time.monotonic() + 5.0
    while any(_still_same(p) for p in all_pids) and time.monotonic() < deadline:
        time.sleep(0.1)

    # Re-scan any still-alive targets + board.db in case a child forked right before SIGTERM.
    alive_roots = [p for p in all_pids if _still_same(p)]
    for db_pid in _db_live_pids(entry, fleet_home):
        if db_pid not in alive_roots:
            alive_roots.append(db_pid)
            identities.setdefault(db_pid, _pid_identity(db_pid))
    if alive_roots:
        table2 = _process_table_posix()
        final_pids = _collect_descendants(alive_roots, table2)
        for p in final_pids:
            identities.setdefault(p, _pid_identity(p))
        final_pgids = _safe_pgids(final_pids, table2)
        _signal_targets(final_pids, final_pgids, getattr(signal, "SIGKILL", signal.SIGTERM))
        kill_deadline = time.monotonic() + 1.0
        while any(_still_same(p) for p in final_pids) and time.monotonic() < kill_deadline:
            time.sleep(0.05)


def vps_dispatch_plan(
    target: str, exp_id: str, arms: dict[str, Any], *, fleet_home: pathlib.Path | None = None
) -> dict[str, Any]:
    """Build a remote port-partitioned launch plan without sending unsolicited remote traffic.

    With fleet_home the allocation is recorded per target, so two experiments planned for the same target never
    share a port; the same experiment planned again keeps its ports.
    """
    lock_cm: contextlib.AbstractContextManager[None] = (
        _registry_lock(fleet_home) if fleet_home is not None else contextlib.nullcontext()
    )
    with lock_cm:
        reg = load_registry(fleet_home) if fleet_home is not None else {"boards": {}}
        held: dict[str, dict[str, int]] = {}
        if isinstance(reg.get("remote_ports"), dict) and isinstance(reg["remote_ports"].get(target), dict):
            held = {e: dict(m) for e, m in reg["remote_ports"][target].items() if isinstance(m, dict)}
        mine = {a: int(p) for a, p in held.get(exp_id, {}).items() if a in arms}
        taken = {int(p) for e, m in held.items() if e != exp_id for p in m.values()} | set(mine.values())
        ports: dict[str, int] = dict(mine)
        for arm_name in sorted(arms):
            if arm_name in ports:
                continue
            free = next((p for p in range(VPS_EXP_PORT_START, VPS_EXP_PORT_END + 1) if p not in taken), None)
            if free is None:
                raise ExpFleetError(f"remote experiment port range {VPS_EXP_PORT_START}-{VPS_EXP_PORT_END} exhausted")
            ports[arm_name] = free
            taken.add(free)
        if fleet_home is not None:
            reg.setdefault("remote_ports", {}).setdefault(target, {})[exp_id] = ports
            save_registry(fleet_home, reg)
    return {
        "place": "vps",
        "target": target,
        "exp": exp_id,
        "port_range": f"{VPS_EXP_PORT_START}-{VPS_EXP_PORT_END}",
        "arms": ports,
        "env_flags": {
            "BOARD_FLEET_MODE": "1",
            "BOARD_NO_FAILOVER": "1",
            "BOARD_SELF_UPDATE": "0",
            "BOARD_NO_BROWSER": "1",
            "BOARD_EXP_ID": exp_id,
        },
    }
