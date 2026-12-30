"""Local and VPS experiment fleet launcher (distinct from board/fleet.py VPS machine registry).

Starts isolated Board processes on throwaway ports (default 7900-7999 locally; 7840-7849 reserved on VPSs)
with BOARD_FLEET_MODE=1, BOARD_NO_FAILOVER=1, BOARD_SELF_UPDATE=0, BOARD_NO_BROWSER=1, fixture_agent and
fake_gh defaults, and a PID-only fleet.json registry so `down` stops only instances it launched.
"""
from __future__ import annotations

import http.client
import json
import os
import pathlib
import shutil
import signal
import socket
import subprocess
import sys
import time
from typing import Any

from .. import compaction, config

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
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(reg, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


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
        merged["agents"] = "fixture-agent"
        fx = merged.setdefault("fixture_agent", {})
        if isinstance(fx, dict):
            fx.setdefault("enabled", True)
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
    env = dict(os.environ if base_env is None else base_env)
    env.pop("BOARD_SESSION", None)
    env.pop("BOARD_SESSION_FILE", None)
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
        env.setdefault("BOARD_FIXTURE_DECIDER_MODE", "stub")
        env.setdefault("BOARD_FIXTURE_TURNS", "1")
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


def _remove_worktree(repo_root: pathlib.Path, wt_dir: pathlib.Path) -> None:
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
    reg = load_registry(fleet_home)
    used_ports = {int(b["port"]) for b in reg["boards"].values() if b.get("port")}
    launched: list[dict[str, Any]] = []
    try:
        _launch_all(
            reg=reg, launched=launched, used_ports=used_ports, exp_id=exp_id, arms=arms, fleet_home=fleet_home,
            repo_root=repo_root, base_sha=base_sha, copies=copies, use_fixture=use_fixture, use_fake_gh=use_fake_gh,
            use_worktree=use_worktree, port_start=port_start, port_end=port_end, base_settings=base_settings,
            wait_ready=wait_ready,
        )
    except BaseException:
        # A later arm failed: stop the arms already started so no half-fleet keeps running or holds ports.
        _rollback(fleet_home, [str(e["name"]) for e in launched])
        raise
    return launched


def _rollback(fleet_home: pathlib.Path, names: list[str]) -> None:
    reg = load_registry(fleet_home)
    for name in names:
        entry = reg["boards"].pop(name, None)
        if entry:
            _stop_entry(entry)
            wt, root = entry.get("worktree") or "", entry.get("repo_root") or ""
            if wt and root:
                _remove_worktree(pathlib.Path(root), pathlib.Path(wt))
    save_registry(fleet_home, reg)


def _launch_all(
    *,
    reg: dict[str, Any],
    launched: list[dict[str, Any]],
    used_ports: set[int],
    exp_id: str,
    arms: dict[str, dict[str, Any]],
    fleet_home: pathlib.Path,
    repo_root: pathlib.Path,
    base_sha: str,
    copies: int,
    use_fixture: bool,
    use_fake_gh: bool,
    use_worktree: bool,
    port_start: int,
    port_end: int,
    base_settings: dict[str, Any] | None,
    wait_ready: bool,
) -> None:
    for arm_name, arm_cfg in arms.items():
        for idx in range(copies):
            name = f"{exp_id}-{arm_name}-{idx}"
            if name in reg["boards"] and _pid_alive(int(reg["boards"][name].get("pid") or 0)):
                raise ExpFleetError(f"board {name!r} is already running")
            port = allocate_port(used_ports, start=port_start, end=port_end)
            used_ports.add(port)
            inst_dir = fleet_home / exp_id / f"{arm_name}-{idx}"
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
            }
            reg["boards"][name] = entry
            launched.append(entry)
            save_registry(fleet_home, reg)
            if wait_ready:
                health = _wait_health(port)
                entry["running_commit"] = str(health.get("running") or "")
                save_registry(fleet_home, reg)


def _proc_stat(pid: int) -> list[str] | None:
    """Fields of /proc/<pid>/stat after the command name (Linux only)."""
    try:
        raw = pathlib.Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return raw.rsplit(")", 1)[-1].split()


def _pid_identity(pid: int) -> str:
    """Start time of the process: a recycled pid has a different one. Empty where /proc is unavailable."""
    stat = _proc_stat(pid)
    return stat[19] if stat and len(stat) > 19 else ""


def _same_process(entry: dict[str, Any]) -> bool:
    """True unless the recorded pid now belongs to a different process than the one the fleet launched."""
    want = str(entry.get("identity") or "")
    pid = int(entry.get("pid") or 0)
    return not want or _pid_identity(pid) == want


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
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


def send_http(board_entry: dict[str, Any], path: str, payload: dict[str, Any], *, timeout_s: float = 15.0) -> dict[str, Any]:
    """Send a JSON POST to a fleet board's loopback HTTP API."""
    port = int(board_entry["port"])
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout_s)
    try:
        conn.request(
            "POST",
            path,
            body=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"},
        )
        resp = conn.getresponse()
        raw = resp.read(1024 * 1024).decode("utf-8")
        if resp.status >= 400:
            raise ExpFleetError(f"HTTP {resp.status} from {path}: {raw[:300]}")
        data = json.loads(raw)
        return data if isinstance(data, dict) else {"raw": data}
    finally:
        conn.close()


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
    reg = load_registry(fleet_home)
    stopped: list[str] = []
    keep: dict[str, Any] = {}
    for name, entry in reg["boards"].items():
        if exp_id and entry.get("exp") != exp_id:
            keep[name] = entry
            continue
        _stop_entry(entry)
        wt = entry.get("worktree") or ""
        root = entry.get("repo_root") or ""
        if remove_worktrees and wt and root:
            _remove_worktree(pathlib.Path(root), pathlib.Path(wt))
        stopped.append(name)
    reg["boards"] = keep
    ports = reg.get("remote_ports")
    if isinstance(ports, dict):
        for target in list(ports):
            if isinstance(ports[target], dict):
                for eid in [e for e in ports[target] if not exp_id or e == exp_id]:
                    ports[target].pop(eid, None)
    save_registry(fleet_home, reg)
    return stopped


def _stop_entry(entry: dict[str, Any]) -> None:
    """Stop one launched board and its process group, but only if the pid is still the process we started."""
    pid = int(entry.get("pid") or 0)
    if not _pid_alive(pid) or not _same_process(entry):
        return
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], check=False, capture_output=True)
        return

    def _signal(sig: int) -> None:
        try:
            # start_new_session made the board its own group leader; kill the whole group, never a foreign one.
            if os.getpgid(pid) == pid:
                os.killpg(pid, sig)
            else:
                os.kill(pid, sig)
        except OSError:
            pass

    _signal(signal.SIGTERM)
    deadline = time.monotonic() + 5.0
    while _pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    if _pid_alive(pid) and _same_process(entry):
        _signal(getattr(signal, "SIGKILL", signal.SIGTERM))


def vps_dispatch_plan(
    target: str, exp_id: str, arms: dict[str, Any], *, fleet_home: pathlib.Path | None = None
) -> dict[str, Any]:
    """Build a remote port-partitioned launch plan without sending unsolicited remote traffic.

    With fleet_home the allocation is recorded per target, so two experiments planned for the same target never
    share a port; the same experiment planned again keeps its ports.
    """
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
