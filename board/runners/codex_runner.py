"""One Codex run for the board, driven through `codex app-server` so the user can steer it while it works.

Started detached by the board:  python -I board/runners/codex_runner.py <run.json>
run.json: {codex, cwd, sid, model, effort, tier, dirs, text, steer_dir, stop_file, gate, alive}
  gate: options for `codex app-server` that start the board's command check before every command and patch (agents.codex_gate)
  alive: the file that check touches at every call; a command that starts while it is missing means the check does
         not run, and the run is stopped (Codex skips a hook it can't load, and then nothing would check the command)

It writes the same JSON lines the board already reads from `codex exec --json`
(thread.started, item.started / item.completed, turn.completed) to stdout, which the
board points at the run's log file, plus:
  {"type": "board.steered", "id": <message id>, "ok": true|false, "error": ...}
Steering: the board drops <steer_dir>/<message id>.json = {"id", "text"}; this runner passes it into the
running turn with turn/steer. Stopping: the board creates stop_file; this runner interrupts the turn and exits.
The runner never touches credentials: a token-refresh request from the app-server is refused.
"""
import logging
import json
from collections import OrderedDict
import os
import signal
import subprocess
import sys
import threading
import time
from typing import IO, Any
import pathlib
import shlex
import shutil

BYPASS = "--dangerously-bypass-hook-trust"
out_lock = threading.Lock()


def emit(ev):
    with out_lock:
        sys.stdout.write(json.dumps(ev, ensure_ascii=True) + "\n")
        sys.stdout.flush()


def kill_tree(proc):
    """Stop the app-server and its sandbox helpers, including a timed-out trust probe."""
    try:
        if sys.platform == "win32":
            if proc.poll() is None:
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], timeout=10,
                               capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.TimeoutExpired):
        pass
    if proc.poll() is None:
        proc.kill()
    proc.wait()


def stop_watch(proc, finished, stop):
    """Bound even a hung initialize or interrupt, before the board kills the runner at 20s."""
    while not finished.wait(0.25):
        if stop.exists():
            if not finished.wait(5):
                kill_tree(proc)
            return


def watch_stop(proc, stop):
    finished = threading.Event()
    threading.Thread(target=stop_watch, args=(proc, finished, stop), daemon=True).start()
    return finished


# The long-lived board imports this function before launching isolated runners.
# A standalone runner still probes for itself. Never persist or accept trust from a log.
_trust_cache: OrderedDict[tuple[Any, ...], str] = OrderedDict()
_trust_lock = threading.Lock()


def trusted_hooks_option(config=None, environ=None) -> str | None:
    run = cfg if config is None else config
    environment = env if environ is None else environ
    home = pathlib.Path(environment.get("CODEX_HOME") or pathlib.Path.home() / ".codex")
    path = home / "config.toml"
    try:
        stamp = path.stat().st_mtime_ns
    except FileNotFoundError:
        stamp = None
    except OSError:
        return None
    flags = tuple(run.get("gate") or ())
    key = (path, stamp, flags, run["codex"], run["cwd"])
    with _trust_lock:
        if key in _trust_cache:
            return _trust_cache[key]
    option = _probe_hooks(flags, run["codex"], run["cwd"], environment, pathlib.Path(run["stop_file"]))
    if option:
        with _trust_lock:
            _trust_cache[key] = option
            if len(_trust_cache) > 32:
                _trust_cache.popitem(last=False)
    return option


SANDBOX_PHRASES = (
    "app runtime provisioning service is unavailable",
    "registered core launch requires an installed app",
)
STRIPPED_ENV = (
    "CLAUDE_CODE_CHILD_SESSION", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT",
    "BOARD_SESSION", "BOARD_SESSION_FILE",
    "CODEX_WINDOWS_REGISTERED_CORE", "CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY",
    "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED", "CODEX_THREAD_ID",
    "CODEX_SESSION_ID", "CODEX_INTERNAL_ORIGINATOR_OVERRIDE", "CODEX_WORK_DESKTOP",
)


def _clean_env(base=None) -> dict[str, str]:
    env = dict(os.environ if base is None else base)
    for key in STRIPPED_ENV:
        env.pop(key, None)
    return env


def _sandbox_error_text(text: Any) -> str:
    low = str(text or "").lower()
    return next((phrase for phrase in SANDBOX_PHRASES if phrase in low), "")


def _probe_hooks(flags, executable, cwd, environment, stop) -> str | None:
    """`codex app-server` ignores --dangerously-bypass-hook-trust: it loads the board's hook (given with -c) as
    "untrusted" and never runs it, so no command of the run would be checked. A short first app-server, started with the
    same hook, lists it with the hash Codex computes; that hash, for the hook of this run only, goes back as
    `-c hooks.state=...` (the same setting Codex saves for a trusted hook, here never saved). None when the list can't
    be read: the run then starts as before and stops at its first command (gate_watch)."""
    environment = _clean_env(environment)
    probe = subprocess.Popen([executable, "app-server", *[a for a in flags if a != BYPASS]], cwd=cwd, stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=environment, text=True, encoding="utf-8",
                             errors="replace", bufsize=1, start_new_session=os.name != "nt", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    p_in: IO[str] = probe.stdin  # type: ignore[assignment]   # both are pipes (PIPE above)
    p_out: IO[str] = probe.stdout  # type: ignore[assignment]
    probe_finished = watch_stop(probe, stop)
    timer = threading.Timer(20.0, kill_tree, args=(probe,))
    timer.start()
    try:
        def ask(rid, method, params):
            p_in.write(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n")
            p_in.flush()
            for line in p_out:
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if msg.get("id") == rid and "method" not in msg:
                    return msg.get("result") or {}
            return {}
        ask(1, "initialize", {"clientInfo": {"name": "board", "title": "the board", "version": "1"}})
        p_in.write(json.dumps({"jsonrpc": "2.0", "method": "initialized"}) + "\n")
        p_in.flush()
        listed = ask(2, "hooks/list", {"cwds": [cwd]}).get("data") or []
        mine = [h for e in listed for h in e.get("hooks") or []
                if h.get("source") == "sessionFlags" and h.get("eventName") == "preToolUse" and h.get("key") and h.get("currentHash")]
        if not mine:
            return None
        return "hooks.state={" + ",".join(f"{json.dumps(h['key'])}={{trusted_hash={json.dumps(h['currentHash'])}}}" for h in mine) + "}"
    except Exception:
        return None
    finally:
        probe_finished.set()
        timer.cancel()
        timer.join()
        kill_tree(probe)


pending: dict[int, threading.Event] = {}
results: dict[int, dict[str, Any]] = {}
next_id = [0]
id_lock = threading.Lock()
send_lock = threading.Lock()
closed = threading.Event()
done = threading.Event()        # the turn (or the compaction) is over, or the app-server went away
turn_ready = threading.Event()
state: dict[str, Any] = {"turn": None, "thread": None, "status": None, "error": None}


def send(obj):
    with send_lock:
        SRV_IN.write(json.dumps(obj) + "\n")
        SRV_IN.flush()


def request(method, params, timeout=120):
    ev = threading.Event()
    with id_lock:
        if closed.is_set():
            raise RuntimeError("app-server closed")
        next_id[0] += 1
        rid = next_id[0]
        pending[rid] = ev
    try:
        send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        if not ev.wait(timeout):
            raise TimeoutError(method)
        with id_lock:
            r = results.pop(rid)
    finally:
        with id_lock:
            pending.pop(rid, None)
            results.pop(rid, None)
    if "error" in r:
        raise RuntimeError(f"{method}: {r['error'].get('message') if isinstance(r['error'], dict) else r['error']}")
    return r.get("result") or {}


def to_exec_item(it):
    ty = it.get("type")
    if ty == "agentMessage":
        return {"type": "agent_message", "text": it.get("text", ""), "id": it.get("id")}
    if ty == "commandExecution":
        item = {"type": "command_execution", "command": it.get("command", ""), "id": it.get("id")}
        if "exit_code" in it or "exitCode" in it:
            item["exit_code"] = it["exit_code"] if "exit_code" in it else it["exitCode"]
        if "status" in it:
            item["status"] = it["status"]
        return item
    if ty == "fileChange":
        return {"type": "file_change", "id": it.get("id")}
    if ty == "mcpToolCall":
        return {"type": "mcp_tool_call", "tool": it.get("tool", ""), "id": it.get("id")}
    return None


APPROVED = "codex-gate-approved.jsonl"          # the board's check writes a line for every shell command it lets through
APPROVAL_MAX_AGE = 600.0                        # seconds an approval of the check stands for the request that follows it
used: set[int] = set()                          # the lines of APPROVED that already answered a request


def shell_key(path: str) -> str:
    """The executable's identity, preserving Windows semantics in cross-platform protocol tests."""
    import ntpath
    return ntpath.normcase(ntpath.normpath(path)) if ntpath.splitdrive(path)[0] else os.path.normcase(os.path.realpath(path))


def known_shell(path: str) -> bool:
    """Only launchers installed on this host may wrap an approved script; a lookalike basename is insufficient."""
    names = ("powershell", "pwsh", "sh", "bash", "zsh", "dash")
    allowed = [found for name in names if (found := shutil.which(name))]
    if local := os.environ.get("LOCALAPPDATA"):
        allowed.append(os.path.join(local, "Microsoft", "WindowsApps", "pwsh.exe"))
    if windows := os.environ.get("SystemRoot"):
        allowed.append(os.path.join(windows, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"))
    return shell_key(path) in {shell_key(value) for value in allowed}


def command_body(command: str) -> str:
    """Decode only a complete known shell wrapper; never match a command inside another command.
    App-server renders argv with shell quoting, including on Windows: its displayed -Command argument is escaped."""
    try:
        # app-server displays argv using shell quoting on every host. Decode that
        # representation once; doubling backslashes again corrupts PowerShell paths.
        argv = shlex.split(command, posix=True)
    except ValueError:
        return command.strip()
    if len(argv) < 3 or not known_shell(argv[0]):
        return command.strip()
    shell = argv[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    if shell in ("powershell", "powershell.exe", "pwsh", "pwsh.exe"):
        flags = [arg.lower() for arg in argv[1:-1]]
        if flags[-1:] == ["-command"] and all(flag in ("-nologo", "-noprofile", "-noninteractive") for flag in flags[:-1]):
            return argv[-1].strip()
    elif shell in ("sh", "bash", "zsh", "dash") and len(argv) == 3 and argv[1] in ("-c", "-lc"):
        return argv[-1].strip()
    return command.strip()


def board_approved(command: str, cwd: str = "") -> bool:
    """Whether the board's command check approved this command (and the approval was not used yet). The sandbox asks
    Codex's client for more than it has (a write outside the folder, the network); the board is the one decider, so the
    answer is yes only for a command its own check just let through (pi_gate.py --codex records it), and no for
    anything else. The request carries the command as Codex runs it (a shell around it, maybe): the recorded text must
    equal its complete script. New records also bind the approval to the actual execution directory."""
    folder = pathlib.Path(str(cfg.get("alive") or "")).parent
    try:
        lines = (folder / APPROVED).read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    for n, line in enumerate(lines):
        if n in used:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        said = str(rec.get("command") or "").strip()
        where = rec.get("cwd")
        if not isinstance(where, str) or not where or not cwd or any(ord(c) < 32 for c in where + cwd) \
                or where.startswith(("\\\\", "//")) or cwd.startswith(("\\\\", "//")) or shell_key(where) != shell_key(cwd):
            continue
        if said and said in (command.strip(), command_body(command)) and 0 <= time.time() - float(rec.get("at") or 0) <= APPROVAL_MAX_AGE:
            used.add(n)
            return True
    return False


def patch_paths(changes):
    """Legacy fileChanges is keyed by path. V2 supplies changes on item/started."""
    if isinstance(changes, dict):
        changes = [{"path": path, "kind": kind} for path, kind in changes.items()]
    if not isinstance(changes, list) or not changes:
        raise ValueError("missing patch targets")
    paths = []
    for change in changes:
        kind = change.get("kind") or {}
        paths.append(change["path"])
        for obj in (change, kind):
            if isinstance(obj, dict):
                paths.extend(obj[k] for k in ("move_path", "movePath") if obj.get(k) is not None)
    if any(not isinstance(p, str) or not p.strip() or p.startswith(("//", "\\\\")) or any(ord(c) < 32 for c in p) for p in paths):
        raise ValueError("invalid patch target")
    return list(dict.fromkeys(paths))


def patch_decision(changes, config, environ):
    """Use the run's hash-checked gate and authenticated Board bridge for each target."""
    try:
        paths = patch_paths(changes)
        argv = json.loads(environ["BOARD_PI_GATE"])["argv"]
        for path in paths:
            call = {"tool": "edit", "input": {"path": path}, "cwd": config["cwd"], "requestApproval": True}
            proc = subprocess.run(argv, input=json.dumps(call), text=True, capture_output=True, env=environ,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=True)
            result = json.loads(proc.stdout)
            if result.get("block") is not False:
                return False, result.get("reason") or "Board did not approve the file change"
        return True, f"Board approved all {len(paths)} file targets"
    except (AttributeError, KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        return False, f"Board could not verify the patch targets or permission bridge ({type(exc).__name__})"


def patch_response(method, params, patches, config, environ):
    legacy = method == "applyPatchApproval"
    key = (params.get("threadId"), params.get("turnId"), params.get("itemId"))
    changes = params.get("fileChanges") if legacy else patches.pop(key, None)
    ok, reason = patch_decision(changes, config, environ)
    if legacy:
        return ("approved" if ok else {"denied": {"rejection": reason}}), reason
    return ("accept" if ok else "decline"), reason


def on_request(msg):
    """The app-server asks the client something. A request to run a command outside what the sandbox allows is answered
    by the board's command check (board_approved): yes for a command the check approved, no for any other. File requests go through the same gate. Never refresh sign-in tokens."""
    m, rid = msg.get("method", ""), msg.get("id")
    params = msg.get("params") or {}
    if m == "item/commandExecution/requestApproval":
        command = params.get("command")
        ok = isinstance(command, str) and board_approved(command, str(params.get("cwd") or ""))
        send({"jsonrpc": "2.0", "id": rid, "result": {"decision": "accept" if ok else "decline"}})
        emit({"type": "board.note", "text": ("accepted" if ok else "declined") + f" an approval request ({m}): the board's check "
              + ("had approved the command" if ok else "had not approved the command")})
    elif m in ("item/fileChange/requestApproval", "applyPatchApproval"):
        decision, reason = patch_response(m, params, state.get("patches", {}), cfg, os.environ)
        emit({"type": "board.note", "text": f"{m}: {reason}"})
        send({"jsonrpc": "2.0", "id": rid, "result": {"decision": decision}})
    elif m == "execCommandApproval":
        send({"jsonrpc": "2.0", "id": rid, "result": {"decision": "denied"}})
    else:
        send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "not supported by the board"}})


def gate_watch():
    """A command started: the board's check must have run for it (or an earlier one) by now. If not, Codex has not
    loaded the check, and nothing looks at the commands of this run: stop it (the thread's next run starts fresh)."""
    alive = pathlib.Path(str(cfg.get("alive") or ""))
    deadline = time.time() + float(cfg.get("alive_wait") or 20.0)
    while time.time() < deadline:
        if alive.exists() or done.is_set():
            return
        time.sleep(0.25)
    state["gate_failed"] = "the board's command check did not run for a command of this run, so the run was stopped"
    emit({"type": "board.note", "text": state["gate_failed"]})
    kill_tree(srv)


def reader():
    try:
        read_messages()
    finally:
        with id_lock:
            closed.set()
            for rid, ev in pending.items():
                results[rid] = {"error": "app-server closed"}
                ev.set()
            pending.clear()
        done.set()


def read_messages():
    watching = [False]
    for line in SRV_OUT:
        try:
            msg = json.loads(line)
        except Exception as error:
            logging.getLogger(__name__).warning("read_messages failed (%s)", type(error).__name__)
            continue
        if "id" in msg and ("result" in msg or "error" in msg) and "method" not in msg:
            if msg["id"] == "board-quota":
                if isinstance(msg.get("result"), dict):
                    emit({"type": "board.quota", "result": msg["result"]})
                continue
            with id_lock:
                ev = pending.pop(msg["id"], None)
                if ev:
                    results[msg["id"]] = msg
                    ev.set()
            continue
        if "id" in msg and "method" in msg:
            on_request(msg)
            continue
        m, p = msg.get("method", ""), msg.get("params") or {}
        if m == "account/rateLimits/updated":
            emit({"type": "board.quota", "method": m, "params": p})
            continue
        if m == "item/fileChange/patchUpdated":
            key = (p.get("threadId"), p.get("turnId"), p.get("itemId"))
            state.setdefault("patches", {})[key] = p.get("changes")
            continue
        if m == "error" and _sandbox_error_text(p.get("error") or p.get("message")):
            state["error"] = p.get("error") or p.get("message")
            state["status"] = "failed"
            done.set()
            return
        if m == "thread/compacted" or (m == "item/completed" and (p.get("item") or {}).get("type") == "contextCompaction"):
            state["compacted"] = True
            if cfg.get("compact"):
                done.set()
            else:                                   # Codex compacted on its own mid-turn: the board must hear it
                emit({"type": "thread.compacted"})
            continue
        if cfg.get("alive") and m == "item/started" and (p.get("item") or {}).get("type") == "commandExecution" and not watching[0]:
            watching[0] = True
            threading.Thread(target=gate_watch, daemon=True).start()
        if m in ("item/started", "item/completed"):
            item = p.get("item") or {}
            if item.get("type") == "fileChange" and item.get("id"):
                key = (p.get("threadId"), p.get("turnId"), item["id"])
                patches = state.setdefault("patches", {})
                if m == "item/started":
                    patches[key] = item.get("changes")
                else:
                    patches.pop(key, None)
            it = to_exec_item(item)
            if it:
                emit({"type": "item.started" if m == "item/started" else "item.completed", "item": it})
            if item.get("type") == "commandExecution" and item.get("status") == "failed":
                if _sandbox_error_text(item.get("aggregatedOutput") or item.get("aggregated_output")):
                    state["error"] = "Windows app runtime provisioning service is unavailable"
                    state["status"] = "failed"
                    done.set()
                    return
        elif m == "thread/tokenUsage/updated":
            # the thread's token usage after a model call: "last" is that call's, "total" the thread's running total
            # (it starts from the earlier turns of a resumed thread). Partition baselines by threadId so native Codex
            # subagents sharing the app-server pipe cannot reset the parent's baseline and re-emit its history.
            tu = p.get("tokenUsage") or {}
            last, total = tu.get("last") or {}, tu.get("total") or {}
            now = {k: int(total.get(k) or 0) for k in ("inputTokens", "cachedInputTokens", "cacheWriteInputTokens", "outputTokens", "reasoningOutputTokens")}
            last_step = {k: int(last.get(k) or 0) for k in now}
            tid_key = str(p.get("threadId") or state.get("thread") or "")
            by_thread = state.setdefault("usage_by_thread", {})
            prev = by_thread.get(tid_key)
            by_thread[tid_key] = now
            if not state.get("turn"):
                continue                                              # replayed baseline during thread/resume before turn/started
            if prev is None or any(now[k] < prev[k] for k in now):
                step = last_step                                  # the first update, or the total began again
            else:
                step = {k: now[k] - prev[k] for k in now}
            if any(step.values()):
                state["usage_sequence"] = state.get("usage_sequence", 0) + 1
                emit({"type": "board.usage", "engine": "codex", "model": state.get("model") or cfg.get("model") or "",
                      "thread_id": tid_key, "turn_id": p.get("turnId"), "scope": "delta", "serviceTier": cfg.get("tier") or "normal",
                      "singleCall": step == last_step, "usageEventId": str(state["usage_sequence"]),
                      "in": max(0, step["inputTokens"] - step["cachedInputTokens"]), "cw": step["cacheWriteInputTokens"],
                      "out": step["outputTokens"], "cr": step["cachedInputTokens"], "re": step["reasoningOutputTokens"]})
        elif m == "turn/started":
            t = (p.get("turn") or {}).get("id")
            if t:
                state["turn"] = t
                turn_ready.set()
        elif m == "turn/completed":
            turn = p.get("turn") or {}
            if not state["turn"] or turn.get("id") == state["turn"]:
                state["status"], state["error"] = turn.get("status"), turn.get("error")
                turn_ready.set()
                done.set()
        elif m == "error":
            emit({"type": "board.note", "text": "codex error: " + json.dumps(p)[:300]})


def skill_inputs(refs):
    """Skills the user linked with /name: Codex's own skill input, the same one its app sends."""
    return [{"type": "skill", "name": s["name"], "path": s["path"]} for s in (refs or []) if s.get("name") and s.get("path")]


def steer_loop():
    while not done.is_set():
        if stop_file.exists():
            if not state["turn"]:
                turn_ready.wait(0.25)
                continue
            try:
                request("turn/interrupt", {"threadId": state["thread"], "turnId": state["turn"]}, timeout=30)
            except Exception as error:
                logging.getLogger(__name__).warning("steer_loop failed (%s)", type(error).__name__)
            done.wait(30)
            done.set()
            break
        if not state["turn"]:
            turn_ready.wait(0.25)
        for f in sorted(steer_dir.glob("*.json")):
            if stop_file.exists() or (not state["turn"] and not done.is_set()):
                break
            try:
                req = json.loads(f.read_text(encoding="utf-8"))
                inflight = f.with_suffix(".inflight")
                f.rename(inflight)
            except Exception as error:
                logging.getLogger(__name__).warning("steer_loop failed (%s)", type(error).__name__)
                continue
            try:
                if stop_file.exists() or done.is_set() or not state["turn"]:
                    raise RuntimeError("no turn is running")
                request("turn/steer", {"threadId": state["thread"], "expectedTurnId": state["turn"],
                                       "input": [{"type": "text", "text": req["text"]}, *skill_inputs(req.get("skills"))]},
                        timeout=60)
                inflight.rename(inflight.with_suffix(".taken"))
                emit({"type": "board.steered", "id": req.get("id"), "ok": True})
            except Exception as e:
                try:
                    inflight.rename(inflight.with_suffix(".rejected"))
                except OSError:
                    pass
                emit({"type": "board.steered", "id": req.get("id"), "ok": False, "error": str(e)[:200]})
        if stop_file.exists() and state["turn"]:
            try:
                request("turn/interrupt", {"threadId": state["thread"], "turnId": state["turn"]}, timeout=30)
            except Exception as error:
                logging.getLogger(__name__).warning("steer_loop failed (%s)", type(error).__name__)
            done.wait(30)
            done.set()
        time.sleep(0.4)


if __name__ == "__main__":
    cfg = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
    steer_dir = pathlib.Path(cfg["steer_dir"])
    steer_dir.mkdir(parents=True, exist_ok=True)
    stop_file = pathlib.Path(cfg["stop_file"])
    if pathlib.Path(str(cfg.get("codex") or "")).suffix.lower() in (".cmd", ".bat"):
        # cmd.exe would read its own meaning into the arguments: the board never starts a .cmd/.bat agent
        emit({"type": "board.note", "text": "runner refused: codex is a .cmd/.bat script; install codex.exe"})
        emit({"type": "turn.failed", "error": "codex is a .cmd/.bat script"})
        raise SystemExit(1)
    # --dangerously-bypass-hook-trust is an option of `codex` itself: `codex app-server` refuses it, so it goes in front
    gate = [str(a) for a in cfg.get("gate") or []]
    args = [cfg["codex"], *[a for a in gate if a == BYPASS], "app-server", *[a for a in gate if a != BYPASS],
            "-c", f"model_reasoning_effort={cfg.get('effort', 'high')}"]
    tier = cfg.get("tier") or ""                    # "" (normal speed): no service tier sent, the model's default
    if tier:
        args += ["-c", f"service_tier={tier}"]
    for kv in cfg.get("config") or []:              # extra `-c key=value` settings for this run only (e.g. a provider)
        args += ["-c", str(kv)]
    if cfg.get("compact_prompt"):                   # how hard the "compact" button squeezes this conversation
        args += ["-c", "compact_prompt=" + json.dumps(cfg["compact_prompt"])]
    if cfg.get("args_file"):                        # a test only asks how the app-server would be started
        pathlib.Path(cfg["args_file"]).write_text(json.dumps(args), encoding="utf-8")
        raise SystemExit(0)
    env = _clean_env()
    if any(a.startswith("hooks.") for a in gate):
        _trust = cfg["hook_trust"] if "hook_trust" in cfg else trusted_hooks_option()
        if _trust:
            args += ["-c", _trust]
        else:
            emit({"type": "board.note", "text": "the board's command check could not be marked trusted for this run"})
    if stop_file.exists():
        raise SystemExit(0)
    # the runner itself has no console (the board starts it detached), so Windows would open a new terminal window
    # for codex.exe: CREATE_NO_WINDOW keeps it invisible
    srv = subprocess.Popen(args, cwd=cfg["cwd"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           env=env, text=True, encoding="utf-8", errors="replace", bufsize=1,
                           start_new_session=os.name != "nt", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    server_finished = watch_stop(srv, stop_file)
    SRV_IN: IO[str] = srv.stdin  # type: ignore[assignment]   # both are pipes (PIPE above)
    SRV_OUT: IO[str] = srv.stdout  # type: ignore[assignment]
    threading.Thread(target=reader, daemon=True).start()
    try:
        request("initialize", {"clientInfo": {"name": "board", "title": "the board", "version": "1"}})
        send({"jsonrpc": "2.0", "method": "initialized"})
        send({"jsonrpc": "2.0", "id": "board-quota", "method": "account/rateLimits/read", "params": {}})
        common = {"approvalPolicy": "on-request", "approvalsReviewer": "user", "sandbox": "workspace-write",
                  **({"model": cfg["model"]} if cfg.get("model") else {}), **({"serviceTier": tier} if tier else {}), "cwd": cfg["cwd"],
                  "config": {"sandbox_workspace_write": {"writable_roots": cfg.get("dirs") or []}}}
        if cfg.get("sid"):
            r = request("thread/resume", dict(common, threadId=cfg["sid"], excludeTurns=True))
        else:
            r = request("thread/start", dict(common, ephemeral=bool(cfg.get("ephemeral"))))
        state["thread"] = (r.get("thread") or {}).get("id") or cfg.get("sid")
        if isinstance(r.get("model"), str) and r["model"]:
            state["model"] = r["model"]                  # the model Codex says it runs (the served slug), not the one asked for
        if cfg.get("compact"):
            # the "compact" button: Codex summarizes the conversation (with compact_prompt) and continues from the summary
            request("thread/compact/start", {"threadId": state["thread"]}, timeout=60)
            done.wait(1200)
            for _ in range(20):                       # the compacted signal can come just after the turn ends
                if state.get("compacted"):
                    break
                time.sleep(0.5)
            emit({"type": "board.compacted", "ok": bool(state.get("compacted")), "status": state["status"]})
            raise SystemExit(0)
        emit({"type": "thread.started", "thread_id": state["thread"]})
        threading.Thread(target=steer_loop, daemon=True).start()
        r = request("turn/start", {"threadId": state["thread"],
                                   "input": [{"type": "text", "text": cfg["text"]}, *skill_inputs(cfg.get("skills"))],
                                   "effort": cfg.get("effort", "high")})
        state["turn"] = state["turn"] or (r.get("turn") or {}).get("id")
        turn_ready.set()
        done.wait()
        if state.get("gate_failed"):
            emit({"type": "turn.failed", "error": state["gate_failed"]})
        else:
            emit({"type": "turn.completed", "status": state["status"], "error": state["error"]})
        emit({"type": "board.finished"})
    except Exception as e:
        emit({"type": "board.note", "text": f"runner failed: {type(e).__name__}: {str(e)[:300]}"})
        emit({"type": "turn.failed", "error": str(e)[:300]})
    finally:
        turn_ready.set()
        server_finished.set()
        kill_tree(srv)
        # messages that arrived too late to steer: the board queues them as normal messages
        for pattern in ("*.json", "*.inflight"):
            for f in steer_dir.glob(pattern):
                try:
                    req = json.loads(f.read_text(encoding="utf-8"))
                    f.rename(f.with_suffix(".rejected"))
                    emit({"type": "board.steered", "id": req.get("id"), "ok": False, "error": "the turn had ended"})
                except Exception as error:
                    logging.getLogger(__name__).warning("codex_runner failed (%s)", type(error).__name__)
