"""Opt-in board updates. Check a detached copy before fast-forwarding clean main.
A separate process watches a restarted release so startup crashes can be rolled back.
"""
from __future__ import annotations

import copy
import functools
import hashlib
import http.client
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
import tempfile
import threading
import time
from contextlib import suppress
from typing import Any

from . import store
from .core import config

REPO: pathlib.Path = config.HERE                     # tests point this at a throwaway clone
LOG: pathlib.Path = config.DATA / "updates.jsonl"
BRANCH = "main"
_BRANCH_NAME_RE = re.compile(r"^[A-Za-z0-9._/-]{1,128}$")
CHECK_EVERY = float(os.environ.get("BOARD_UPDATE_CHECK_S") or 300)     # s between looks at origin/<branch>
SETTLE = float(os.environ.get("BOARD_UPDATE_SETTLE_S") or 180)         # s after tracked branch last moved: a burst is one update
MIN_GAP = float(os.environ.get("BOARD_UPDATE_GAP_S") or 1800)          # s between two updates
QUIET = float(os.environ.get("BOARD_UPDATE_QUIET_S") or 180)           # s without a click or key on the page
# a change only to these needs no restart: the page is served from the last commit, docs and tests aren't loaded
NO_RESTART = ("static/", "docs/", "tests/", ".github/")

_lock = threading.Lock()
_last_active = 0.0                                   # time.time() of the page's last click or key (seen())
_s: dict[str, Any] = {"checked": 0.0, "target": "", "seenAt": 0.0, "state": "current", "why": "", "logged": "",
                      "busy": False}


def _valid_branch(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    name = value.strip()
    if (
        not name
        or not _BRANCH_NAME_RE.fullmatch(name)
        or name.startswith(("-", "/", "."))
        or name.endswith(("/", "."))
        or ".." in name
        or "//" in name
    ):
        return ""
    return name


def _upstream_branch() -> str:
    """Return `<branch>` when REPO's checked-out branch tracks `origin/<branch>`, else ''."""
    if not (REPO / ".git").exists():
        return ""
    rc, upstream = _git_safe("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}", timeout=10)
    if rc != 0 or not upstream.startswith("origin/"):
        return ""
    return _valid_branch(upstream.split("/", 1)[1])


def target_branch(upstream: str | None = None, cfg: dict[str, Any] | None = None) -> str:
    """Resolve the branch this checkout tracks: explicit env/settings, checkout upstream, or BRANCH. ``upstream``: the
    checkout's upstream as already read (GET /api/health's snapshot); None reads it now (one git process). ``cfg``: the
    board settings as already read; None reads them now."""
    env_branch = _valid_branch(os.environ.get("BOARD_SELF_UPDATE_BRANCH"))
    if env_branch:
        return env_branch
    settings = (config.settings() if cfg is None else cfg).get("self_update") or {}
    if isinstance(settings, dict):
        cfg_branch = _valid_branch(settings.get("branch"))
        if cfg_branch:
            return cfg_branch
    if upstream is None:
        upstream = _upstream_branch()
    if upstream:
        return upstream
    return BRANCH


def mode(cfg: dict[str, Any] | None = None) -> str:
    """Effective mode, including the legacy environment opt-in/disable. ``cfg``: the board settings as already read."""
    override = os.environ.get("BOARD_SELF_UPDATE")
    settings = (config.settings() if cfg is None else cfg).get("self_update") or {}
    mode = settings.get("mode") if isinstance(settings, dict) else None
    if mode in ("off", "manual", "auto"):
        return "off" if mode == "auto" and override == "0" else mode
    return "auto" if override == "1" else "manual"


def enabled() -> bool:
    return mode() == "auto"


def _git(*args: str, timeout: float = 60) -> tuple[int, str]:
    try:
        r = subprocess.run(["git", "--no-optional-locks", "-C", str(REPO), *args], capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace", creationflags=config.NO_WINDOW if os.name == "nt" else 0)
        return r.returncode, (r.stdout or "").strip() or (r.stderr or "").strip()
    except (OSError, subprocess.SubprocessError) as e:
        return 1, type(e).__name__


def _rev(ref: str) -> str:
    rc, out = _git("rev-parse", "--verify", "-q", ref + "^{commit}", timeout=10)
    return out if rc == 0 else ""


START = ""                                            # the commit this process's code came from (set by mark_start)


def mark_start() -> None:
    global START
    START = _rev("HEAD")


def _explicit_branch(cfg: dict[str, Any] | None = None) -> str:
    """The branch the board was told to run (BOARD_SELF_UPDATE_BRANCH or the self_update.branch setting), '' if none."""
    env_branch = _valid_branch(os.environ.get("BOARD_SELF_UPDATE_BRANCH"))
    if env_branch:
        return env_branch
    settings = (config.settings() if cfg is None else cfg).get("self_update") or {}
    return _valid_branch(settings.get("branch")) if isinstance(settings, dict) else ""


def mismatch_text(branch: str, commit: str, tracked: str, running: bool = False) -> str:
    """What the board says when its folder holds another branch than the one it is set to run: at start (it starts
    nothing) or, with ``running``, in GET /api/health (the board already runs and keeps serving the code it loaded)."""
    held = f"{branch} ({commit[:7]})" if branch not in ("", "HEAD") else f"no branch, a detached commit ({commit[:7]})"
    head = f"The board's folder {REPO} holds {held}, but this board is set to run {tracked}"
    back = f"git -C {REPO} switch {tracked}"
    if running:
        return (f"{head}: the folder and the code this board loaded are not the same branch. It keeps serving the code "
                f"it started with and will not update. Switch the folder back ({back}) or change the board's branch "
                f"setting, then restart it.")
    return (f"{head}: the folder and the code it would serve are not the same branch. Nothing was started. Switch the "
            f"folder back ({back}) or change the board's branch setting, then start it again.")


def folder_mismatch() -> str:
    """'' when the board may serve from its folder; else the sentence that names the mismatch. It applies to a board
    that is told which branch to run: self-update on (auto) or a branch set by name. Another branch in the folder
    means the code that would serve is not the branch the board reports. BOARD_ALLOW_OTHER_BRANCH=1 skips the check
    (a developer running a work branch on purpose). A folder git cannot read is not refused."""
    if os.environ.get("BOARD_ALLOW_OTHER_BRANCH") == "1" or not (REPO / ".git").exists():
        return ""
    cfg = config.settings()
    if mode(cfg) != "auto" and not _explicit_branch(cfg):
        return ""
    rc, branch = _git_safe("symbolic-ref", "--short", "-q", "HEAD")
    if rc not in (0, 1) or (rc == 1 and branch):          # 1 with no output is a detached HEAD; anything else, git failed
        return ""
    tracked = target_branch(cfg=cfg)
    if branch == tracked:
        return ""
    return mismatch_text(branch, START or _git_safe("rev-parse", "HEAD")[1], tracked)


def seen(now: float | None = None) -> None:
    """The page says the user clicked or typed (POST /api/seen)."""
    global _last_active
    _last_active = time.time() if now is None else now


def log(entry: dict[str, Any]) -> None:
    entry = {"at": store.now(), **entry}
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError as e:
        print("updates log:", type(e).__name__, e, flush=True)


def last_applied() -> float:
    """When the last update was applied (from the log, so the gap holds across restarts), 0 if never."""
    try:
        lines = LOG.read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0.0
    for line in reversed(lines):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("event") in ("applied", "restart") and e.get("ts"):
            return float(e.get("ts") or 0)
    return 0.0


def signature_at(commit: str) -> str:
    """policy.signature() as the code of that commit computes it, with the policy file in force (policy.py is stdlib
    only and imports nothing of the board's, so it runs alone). "" when it can't be told."""
    rc, src = _git("show", f"{commit}:board/policy.py", timeout=20)
    if rc != 0:
        return ""
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="board-sig-"))
    try:
        (tmp / "board").mkdir()
        (tmp / "board" / "policy.py").write_text(src + "\n", encoding="utf-8")
        # policy.py reads the provider CLI's name from the adapter file in deploy/vps: that commit's, else this folder's
        rc, listing = _git("ls-tree", "--name-only", commit, "deploy/vps/", timeout=20)
        names = [n for n in listing.split() if n.endswith(".py")] if rc == 0 else []
        (tmp / "deploy" / "vps").mkdir(parents=True)
        for name in names:
            rc, text = _git("show", f"{commit}:{name}", timeout=20)
            if rc == 0:
                (tmp / name).write_text(text, encoding="utf-8")
        if not names:
            for path in (config.HERE / "deploy" / "vps").glob("*.py"):
                shutil.copyfile(path, tmp / "deploy" / "vps" / path.name)
        env = dict(os.environ, BOARD_HOME=str(config.HERE))
        code = "import sys; sys.path.insert(0, sys.argv[1]); import policy; print(policy.signature())"
        r = subprocess.run([sys.executable, "-I", "-c", code, str(tmp / "board")], capture_output=True, text=True, timeout=60,
                           env=env, cwd=str(tmp), creationflags=config.NO_WINDOW if os.name == "nt" else 0)
        out = (r.stdout or "").strip().splitlines()
        return out[-1] if r.returncode == 0 and out else ""
    except (OSError, subprocess.SubprocessError):
        return ""
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


_sigs: dict[str, tuple[str, str]] = {}


def signatures(head: str, target: str) -> tuple[str, str]:
    """signature_at for both, looked up once per pair and version of the policy file."""
    from . import policy
    try:
        st = policy.policy_file().stat()
        key = f"{head}|{target}|{st.st_mtime_ns}|{st.st_size}"
    except OSError:
        key = f"{head}|{target}|-"
    if key not in _sigs:
        _sigs.clear()
        _sigs[key] = (signature_at(head), signature_at(target))
    return _sigs[key]


def on_github() -> bool:
    """The folder's origin is on GitHub, so main's checks can be asked (a test board's local origin has none)."""
    rc, url = _git("remote", "get-url", "origin", timeout=10)
    return rc == 0 and "github.com" in url.lower()


def main_checks(commit: str) -> str:
    """Return an empty string for passing checks or a non-GitHub origin."""
    if not on_github():
        return ""
    if not shutil.which("gh"):
        return "unknown"
    from . import ghcalls                            # counted, and held back while GitHub's limit is low
    # every look while an update waits (each few seconds) asks this: one answer a minute at most, finished or not (a
    # re-run can turn a green result red or a red one green, so nothing finished is kept longer)
    got = ghcalls.json_call("selfupdate", ["run", "list", "--commit", commit, "--json", "status,conclusion,event"],
                            cwd=str(REPO), timeout=30, ttl=60)
    if not isinstance(got, list):
        return "unknown"
    runs = [x for x in got if isinstance(x, dict) and x.get("event") == "push"]
    if any(x.get("status") == "completed" and x.get("conclusion") in ("failure", "timed_out") for x in runs):
        return "red"
    if not runs or any(x.get("status") != "completed" for x in runs):
        return "pending"                              # still running, or its run isn't there yet
    if not any(x.get("conclusion") == "success" for x in runs):
        return "pending"                              # cancelled by a newer merge's run: never checked
    return ""


def main_runs() -> dict[str, list[dict[str, Any]]] | None:
    """The tracked branch's recent push runs by commit (one gh call for all of them), or None when gh can't tell."""
    if not shutil.which("gh"):
        return None
    from . import ghcalls
    branch = target_branch()
    got = ghcalls.json_call("selfupdate", ["run", "list", "--branch", branch, "--event", "push", "--limit", "40",
                                           "--json", "headSha,status,conclusion"], cwd=str(REPO), timeout=30, ttl=60)
    if not isinstance(got, list):
        return None
    by: dict[str, list[dict[str, Any]]] = {}
    for x in got:
        if isinstance(x, dict) and x.get("headSha"):
            by.setdefault(str(x["headSha"]), []).append(x)
    return by


def main_green(commit: str) -> bool:
    """The tracked branch's checks ran on that commit and passed (a cancelled run, superseded by a newer merge, is no pass)."""
    runs = (main_runs() or {}).get(commit) or []
    return bool(runs) and all(x.get("status") == "completed" for x in runs)         and any(x.get("conclusion") == "success" for x in runs)         and not any(x.get("conclusion") in ("failure", "timed_out") for x in runs)


def newest_green(head: str, tip: str, most: int = 30) -> str:
    """The newest commit on the tracked branch after the folder's whose checks passed, "" if none. While merges come in all day,
    the branch tip is nearly always still being checked (or its run was cancelled by the next merge's): waiting for a
    green tip would mean never updating (13 Dec)."""
    rc, out = _git("rev-list", "--first-parent", f"--max-count={most}", f"{head}..{tip}", timeout=20)
    if rc != 0:
        return ""
    return next((c for c in out.split() if c != tip and main_green(c)), "")


def needs_restart(old: str, new: str) -> bool:
    rc, out = _git("diff", "--name-only", old, new, timeout=20)
    if rc != 0:
        return True
    return any(not (f.startswith(NO_RESTART) or f.endswith(".md")) for f in out.splitlines() if f.strip())


def busy() -> list[str]:
    """What a restart would cut into: a thread being decided, a card waiting for its answer, a run without a pid."""
    from . import intake, runs
    why = list(runs.restart_blockers())
    with store.lock:
        cards = [p.get("thread") for p in store.state.get("permissions") or []
                 if isinstance(p, dict) and p.get("state") in ("waiting", "deciding")]
        if intake.running() is not None:
            why.append("the orchestrator is handling intake")
    if cards:
        why.append(f"a card waits for its answer ({', '.join(sorted(set(map(str, cards))))})")
    return why


def _set(state: str, why: str = "", target: str = "", log_it: bool = False, **extra: Any) -> None:
    """The status the page shows; a hold is logged once per (target, reason)."""
    _s["state"], _s["why"] = state, why
    key = f"{target}|{state}|{why}"
    if log_it and _s.get("logged") != key:
        _s["logged"] = key
        log({"event": state, "old": _rev("HEAD"), "new": target, "why": why, **extra})


def tick(now: float | None = None, force: bool = False) -> str:
    """One look: fetch the tracked branch, and apply what came when nothing stands in the way. Returns the state it left."""
    if store.has_save_problem():
        _set("held", "state persistence is degraded")
        return "held"
    now = time.time() if now is None else now
    fetch = force or now - _s["checked"] >= CHECK_EVERY
    if not fetch and not _s["target"]:
        return str(_s["state"])                       # nothing pending: the next look fetches
    tracked = target_branch()
    rc, branch = _git("symbolic-ref", "--short", "-q", "HEAD", timeout=10)
    if rc != 0 or branch != tracked:
        _set("off", f"the board's folder is on {branch or 'no branch'}, not {tracked}")
        return "off"
    if fetch:
        _s["checked"] = now
        rc, _out = _git("fetch", "-q", "origin", tracked)
        if rc != 0:
            _set("waiting", f"{tracked} could not be fetched")
            return "waiting"
    head, target = _rev("HEAD"), _rev(f"origin/{tracked}")
    if not head or not target:
        _set("waiting", f"git could not name the folder's commit or {tracked}'s")
        return "waiting"
    # the code that runs is START's: the folder may have moved without a restart (a pull by hand, or a pull that
    # reached the tracked branch but reported an error), and then the Python that came with it still waits to be loaded
    running = START if START and _git("merge-base", "--is-ancestor", START, head, timeout=10)[0] == 0 else head
    if head == target and (running == head or not needs_restart(running, head)):
        _s["target"] = ""
        _set("current")
        return "current"
    rc, _ = _git("merge-base", "--is-ancestor", head, target, timeout=10)
    if rc != 0:
        _set("held", f"the board's folder has commits {tracked} doesn't: only a fast-forward is done", target, True)
        return "held"
    rc, dirty = _git("status", "--porcelain", "--untracked-files=no", timeout=20)
    if rc != 0 or dirty:
        _set("held", "the board's folder has uncommitted changes", target, True)
        return "held"
    checks = main_checks(target) if head != target else ""
    if checks and not force:
        green = newest_green(head, target)            # an older commit of the tracked branch that passed is still an update
        if green:
            target = green
        else:
            if target != _s["target"]:
                _s["target"], _s["seenAt"] = target, now   # looked at again each round, not only at the next fetch
            if checks == "red":
                _set("held", f"{tracked}'s checks are red on the new commit", target, True)
                return "held"
            _set("waiting", f"GitHub can't say right now whether {tracked}'s checks passed" if checks == "unknown"
                 else f"{tracked}'s checks are still running on the new commit")
            return "waiting"
    if rejected(target):
        _set("held", "this commit failed its health check", target)
        return "held"
    if target != _s["target"]:                        # settles per commit to take, not per move of the tip
        _s["target"], _s["seenAt"] = target, now
    restart = needs_restart(running, target)
    if restart and not force:
        old_sig, new_sig = signatures(running, target)
        if not old_sig or not new_sig or old_sig != new_sig:
            _set("held", "the new code reads the policy differently: its first start decides every waiting thread "
                         "again. Update when you choose (board settings, update now)", target, True,
                 sig_old=old_sig, sig_new=new_sig)
            return "held"
    if not force:
        if now - _s["seenAt"] < SETTLE:
            _set("ready", f"{tracked} moved a moment ago: waiting for more merges")
            return "ready"
        gap = now - last_applied()
        if gap < MIN_GAP:
            _set("ready", f"updates are at least {int(MIN_GAP // 60)} min apart")
            return "ready"
        if now - _last_active < QUIET:
            _set("ready", "you are using the page: it updates once you leave it a while")
            return "ready"
    why = busy()
    if why:
        _set("ready", "waits: " + "; ".join(why))
        return "ready"
    if head == target:                                # nothing to pull: only the restart that loads the code
        _s["target"], _s["logged"] = "", ""
        return restart_now(running, head, now, "the folder is newer than the code that runs")
    return apply(head, target, restart, now, force)


SLOW_WHY = "this PC was too slow for the canary (it timed out three times): the commit is not marked bad"
ROLLBACK_SHA = ""
CANARY_SECONDS = 10.0
HEALTH_TIMEOUT = 10.0
PROBATION = 60.0
CANARY_FLOOR = 12.0                                   # s: the probe's deadline never drops below this
WORKTREE_SECONDS = 600.0                              # s: its own bound for the checkout, apart from the probe's deadline
TIMEOUT_CAP = 3                                       # canaries that only ran out of time, on one commit, then the hold
TIMEOUT_BACKOFF = 300.0                               # s before the second try; doubles for each further one
_blacklist: set[str] = set()
_timeouts: dict[str, tuple[int, float]] = {}          # commit -> (tries that ran out of time, time.time() of the last)
_TIMEOUT_WHY = ("worktree: TimeoutExpired", "TimeoutError")   # how a canary that failed only on time reads in a log


def canary_timeout() -> float:
    """The probe's deadline: CANARY_FLOOR, or self_update.canary_timeout_s in board-settings.json when that is more."""
    cfg = config.setting("self_update", {})
    raw = cfg.get("canary_timeout_s") if isinstance(cfg, dict) else None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw != raw:
        return CANARY_FLOOR
    return max(CANARY_FLOOR, min(float(raw), 3600.0))


def timed_out(why: str) -> bool:
    """A canary reason that says the PC was too slow, not that the commit is bad (also how old log rows read)."""
    return why.startswith(_TIMEOUT_WHY)


def pc_fault(why: str) -> bool:
    """Too slow, or the worktree could not be made at all: the PC's doing, not the commit's."""
    return timed_out(why) or why.startswith("worktree: ")


def _timeout_rows(target: str) -> tuple[int, float]:
    """Tries on `target` that ran out of time, and when the last was, from the log and this process."""
    n, last = _timeouts.get(target, (0, 0.0))
    try:
        with LOG.open(encoding="utf-8") as f:
            for line in f:
                with suppress(ValueError, TypeError):
                    row = json.loads(line)
                    if isinstance(row, dict) and row.get("event") == "canary-timeout" and row.get("new") == target:
                        n, last = max(n, int(row.get("tries") or 0)), max(last, float(row.get("ts") or 0))
    except OSError:
        pass
    _timeouts[target] = (n, last)
    return n, last


def too_slow(target: str) -> bool:
    return _timeout_rows(target)[0] >= TIMEOUT_CAP


def retry_in(target: str, now: float) -> float:
    """Seconds until a commit whose canary ran out of time may be tried again (0: now)."""
    n, last = _timeout_rows(target)
    if not n or n >= TIMEOUT_CAP:
        return 0.0
    return max(0.0, last + TIMEOUT_BACKOFF * 2 ** (n - 1) - now)


def rejected(target: str) -> bool:
    """Remember bad releases across process restarts, including a rollback."""
    if target not in _blacklist:
        try:
            with LOG.open(encoding="utf-8") as f:
                for line in f:
                    with suppress(ValueError):
                        row = json.loads(line)
                        if isinstance(row, dict):
                            if row.get("event") == "canary-failed" and not timed_out(str(row.get("why") or "")):
                                _blacklist.add(str(row.get("new")))
                            elif row.get("event") == "auto-rollback":
                                _blacklist.add(str(row.get("old")))
        except OSError:
            pass
    return target in _blacklist


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("health check timed out")
    return left


def _expire(sock: socket.socket) -> None:
    # Socket timeouts alone reset with every byte. Bound even a response that trickles in.
    with suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)


def _get(port: int, path: str, deadline: float, cookie: str = "") -> tuple[bytes, str]:
    """Only speak to loopback. Never follow a redirect off the board."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=_remaining(deadline))
    timer = None
    try:
        conn.connect()
        timer = threading.Timer(_remaining(deadline), _expire, args=(conn.sock,))
        timer.start()
        conn.request("GET", path, headers={"Cookie": cookie} if cookie else {})
        with conn.getresponse() as r:
            if path == "/" and not cookie and r.status in (302, 303) and r.getheader("Location") == "/":
                cookie = (r.getheader("Set-Cookie") or "").split(";")[0]
                if not cookie:
                    raise ValueError("no board cookie")
                return _get(port, path, deadline, cookie)
            if r.status != 200:
                raise ValueError(f"{path}: HTTP {r.status}")
            if path == "/api/events":
                for line in r:
                    _remaining(deadline)
                    if line.startswith(b"data:"):
                        return line[5:], cookie
                raise ValueError("missing first event")
            return r.read(), cookie
    finally:
        if timer:
            timer.cancel()
        conn.close()


def _probe(port: int, deadline: float) -> None:
    body, cookie = _get(port, "/", deadline)
    html = body.decode("utf-8")
    if not html or any(x in html for x in ("\xe2\u20ac", "\xc2\xb7", "\xc3\xa9", "\ufffd")):
        raise ValueError("invalid page text")
    _get(port, "/static/board.js", deadline, cookie)
    state = json.loads(_get(port, "/api/state", deadline, cookie)[0])
    if not isinstance(state, dict) or "threads" not in state:
        raise ValueError("missing threads")
    json.loads(_get(port, "/api/stats", deadline, cookie)[0])
    event_end = min(deadline, time.monotonic() + 3)
    event = json.loads(_get(port, "/api/events", event_end, cookie)[0])
    _remaining(event_end)
    if not isinstance(event, dict) or event.get("full") is not True:
        raise ValueError("missing full state event")


def _stop_canary(proc: subprocess.Popen[bytes]) -> None:
    if sys.platform == "win32":
        with suppress(OSError, subprocess.SubprocessError):
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=5)
    else:
        with suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=5)


def canary_check(target_sha: str, timeout_s: float | None = None) -> tuple[bool, str]:
    """Try the commit in a detached worktree. Creating it has its own bound (WORKTREE_SECONDS); the probe's deadline
    (timeout_s, default canary_timeout()) starts once the worktree exists."""
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="board-canary-")).resolve()
    wt, data, err = tmp / "wt", tmp / "data", tmp / "stderr"
    proc = None
    deadline = 0.0
    try:
        rc, why = _git("worktree", "add", "--detach", str(wt), target_sha, timeout=WORKTREE_SECONDS)
        if rc:
            return False, f"worktree: {why[:200]}"
        deadline = time.monotonic() + (canary_timeout() if timeout_s is None else timeout_s)
        data.mkdir()
        if config.STATE_FILE.is_file():
            with store.lock:
                snapshot = copy.deepcopy(store.state)
            (data / "state.json").write_text(json.dumps(snapshot), encoding="utf-8")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        env = dict(os.environ, BOARD_PORT=str(port), BOARD_DATA=str(data), BOARD_CANARY="1",
                   BOARD_SELF_UPDATE="0", BOARD_NO_BROWSER="1", BOARD_CLEANUP="0")
        for key in ("BOARD_SESSION", "BOARD_SESSION_FILE", "BOARD_ROLLBACK_SHA", "BOARD_PAGE_FROM_DISK"):
            env.pop(key, None)
        with err.open("wb") as stream:
            proc = subprocess.Popen([sys.executable, "-I", str(wt / "server.py")], env=env, cwd=wt,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stream,
                                    start_new_session=os.name != "nt")
        until = time.monotonic() + CANARY_SECONDS
        while proc.poll() is None:
            try:
                _probe(port, deadline)
                break
            except ConnectionRefusedError:
                time.sleep(min(.05, _remaining(deadline)))
        else:
            raise RuntimeError(f"server exited ({proc.returncode})")
        while time.monotonic() < until:
            if proc.poll() is not None:
                raise RuntimeError(f"server exited ({proc.returncode})")
            time.sleep(min(.1, _remaining(deadline), max(0, until - time.monotonic())))
        _remaining(deadline)
        if proc.poll() is not None:
            raise RuntimeError("server exited during probes")
        stderr = err.read_text(encoding="utf-8", errors="replace")
        for marker in ("Traceback", "KeyError", "SyntaxError", "ImportError"):
            if marker in stderr:
                return False, f"server stderr: {marker}"
        return True, ""
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
        if (deadline and isinstance(exc, (OSError, http.client.HTTPException)) and not isinstance(exc, TimeoutError)
                and time.monotonic() >= deadline):
            reason = f"TimeoutError: {reason}"        # the deadline cut the connection (_expire): it ran out of time
        if err.exists():
            with suppress(OSError):
                lines = err.read_text(encoding="utf-8", errors="replace").strip().splitlines()
                if lines:
                    reason += " " + lines[-1][:160]
        return False, reason
    finally:
        try:
            if proc is not None:
                _stop_canary(proc)
        finally:
            removed = False
            try:
                removed = _git("worktree", "remove", "--force", str(wt), timeout=WORKTREE_SECONDS)[0] == 0
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
                if removed:
                    _git("worktree", "prune")
                else:
                    _git("worktree", "prune", "--expire", "now")


def mark_lkg() -> bool:
    """Only promote the release we actually observed serving."""
    tracked = target_branch()
    return bool(START and START == _rev("HEAD")
                and _git("symbolic-ref", "--short", "-q", "HEAD") == (0, tracked)
                and _git("status", "--porcelain", "--untracked-files=no") == (0, "")
                and _git("tag", "-f", "lkg-live", START)[0] == 0)


def rollback_to(sha: str) -> bool:
    """Never reset a moved branch or discard local edits during probation."""
    old = _rev("HEAD")
    tracked = target_branch()
    if (not sha or old != START or old == sha or _rev(sha) != sha
            or _git("symbolic-ref", "--short", "-q", "HEAD") != (0, tracked)
            or _git("status", "--porcelain", "--untracked-files=no") != (0, "")
            or _git("merge-base", "--is-ancestor", sha, old)[0]):
        return False
    if _git("reset", "--hard", sha)[0]:
        return False
    _blacklist.add(old)
    log({"event": "auto-rollback", "old": old, "new": sha})
    return True


def supervisor_command() -> list[str]:
    """The monitor owns the child, so even an import error before app.main is observable."""
    code = "import sys; sys.path.insert(0, sys.argv[1]); from board import selfupdate; selfupdate.supervise()"
    return [sys.executable, "-I", "-c", code, str(REPO)]


def _launch(supervised: bool = False) -> tuple[subprocess.Popen[bytes], pathlib.Path]:
    # config consumed the previous one-use session file on import. Hand it on without exposing the cookie in argv.
    fd, path = tempfile.mkstemp(dir=config.DATA / "runtime", prefix="session-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(config.SESSION)
        env = config.clean_env(strip_session=True)
        env["BOARD_SESSION_FILE"] = path
        if supervised:
            env["BOARD_SUPERVISED"] = "1"
        flags = (0x00000200 | config.NO_WINDOW) if os.name == "nt" else 0
        return subprocess.Popen([sys.executable, "-I", str(REPO / "server.py")], cwd=str(REPO),
                                stdin=subprocess.DEVNULL, creationflags=flags, close_fds=True, env=env), pathlib.Path(path)
    except Exception:
        pathlib.Path(path).unlink(missing_ok=True)
        raise


def _healthy(proc: subprocess.Popen[bytes] | None = None) -> bool:
    end = time.monotonic() + PROBATION
    last_ok = time.monotonic()
    checked = False
    while proc is None or proc.poll() is None:
        try:
            deadline = min(last_ok + HEALTH_TIMEOUT, time.monotonic() + 5)
            if not checked or time.monotonic() >= end:
                _probe(config.PORT, deadline)
                checked = True
            else:
                cookie = f"board_session_{config.PORT}={config.SESSION}"
                state = json.loads(_get(config.PORT, "/api/state", deadline, cookie)[0])
                if not isinstance(state, dict) or "threads" not in state:
                    raise ValueError("missing threads")
            _remaining(deadline)
            last_ok = time.monotonic()
            if last_ok >= end:
                return proc is None or proc.poll() is None
        except (OSError, ValueError, AttributeError, http.client.HTTPException):
            if time.monotonic() - last_ok >= HEALTH_TIMEOUT:
                return False
        time.sleep(1)
    return False


def supervise() -> None:
    sha = os.environ.pop("BOARD_ROLLBACK_SHA")
    mark_start()
    try:
        child, handoff = _launch(supervised=True)
    except OSError as exc:
        log({"event": "launch-failed", "why": str(exc)})
    else:
        try:
            if _healthy(child):
                mark_lkg()
                return
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
        finally:
            handoff.unlink(missing_ok=True)
    if rollback_to(sha):
        _launch()
    else:
        log({"event": "rollback-blocked", "old": START, "new": sha})


def _record_boundary(old: str, new: str, event: str, ts: float, branch: str | None = None) -> None:
    """A release that landed on main goes into the metrics history (board/metrics_feedback.py), and the opt-in
    post-release evaluation starts in the background. Never lets a failure stop the update."""
    try:
        from . import metrics_feedback
        branch = branch if branch is not None else target_branch()
        rc, subject = _git_safe("log", "-1", "--format=%s", new, timeout=20)
        row = metrics_feedback.record_release_boundary(
            LOG.parent, branch=branch, old_commit=old, new_commit=new, event=event, ts=ts,
            subject=subject if rc == 0 else "", pr_number=metrics_feedback.pr_number_of(subject) if rc == 0 else None)
        if row is not None:
            metrics_feedback.maybe_trigger_on_release(LOG.parent, boundary=row, repo_dir=REPO)
    except Exception as exc:                          # the metrics history must never hold an update back
        print("release boundary:", type(exc).__name__, exc, flush=True)


def apply(head: str, target: str, restart: bool, now: float, force: bool) -> str:
    global START
    if rejected(target):
        _set("held", "this commit failed its health check", target)
        return "held"
    if too_slow(target):
        _set("held", SLOW_WHY, target, True)
        return "held"
    wait = retry_in(target, time.time())
    if wait > 0:
        _set("waiting", f"the canary ran out of time on this commit: trying again in {int(wait // 60) + 1} min", target)
        return "waiting"
    ok, reason = canary_check(target)
    if not ok and pc_fault(reason):
        from . import events
        n = _timeout_rows(target)[0] + 1
        _timeouts[target] = (n, time.time())
        log({"event": "canary-timeout", "old": head, "new": target, "why": reason, "tries": n, "ts": time.time()})
        if n >= TIMEOUT_CAP:
            _set("held", SLOW_WHY, target, True)
            events.record_event("BOARD", "blocked", f"Update {target[:12]}: {SLOW_WHY}", level="now")
            return "held"
        _set("waiting", f"the canary ran out of time ({n} of {TIMEOUT_CAP}): trying again later", target)
        return "waiting"
    if not ok:
        from . import events
        _blacklist.add(target)
        _set("held", f"canary failed: {reason}", target)
        log({"event": "canary-failed", "old": head, "new": target, "why": reason})
        events.record_event("BOARD", "blocked", f"Update {target[:12]} failed its canary: {reason}", level="now")
        return "held"
    tracked = target_branch()
    if (_rev("HEAD") != head or _git("symbolic-ref", "--short", "-q", "HEAD") != (0, tracked)
            or _git("status", "--porcelain", "--untracked-files=no") != (0, "")):
        _set("held", "the folder changed during the canary", target, True)
        return "held"
    if store.has_save_problem():
        _set("held", "state persistence is degraded")
        return "held"
    # the fetched commit itself, fast-forward only: a second pull would read FETCH_HEAD, which another git command
    # in the same folder may be writing at that moment ("Cannot fast-forward to multiple branches", 13 Dec)
    rc, out = _git("merge", "--ff-only", "-q", target, timeout=120)
    new = _rev("HEAD")
    if new != target:                                 # judged by where the folder is, not by git's exit code
        _set("held", "the fast-forward failed: " + out[:200], target, True)
        return "held"
    log({"event": "applied", "ts": now, "old": head, "new": new, "restart": restart, "by": "you" if force else "board",
         **({"note": "git reported an error, but the folder reached the new commit: " + out[:200]} if rc != 0 else {})})
    _record_boundary(head, new, "applied", now, tracked)
    _s["target"], _s["logged"] = "", ""
    if not restart:
        START = new  # A vetted page-only release is compatible with the loaded Python.
        _set("current")
        return "current"
    why = busy()                                      # a decision may have started during the pull
    if why:
        _set("ready", "pulled; the restart waits: " + "; ".join(why))
        _s["restartDue"] = new
        return "ready"
    return restart_now(START or head, new, now)


RESTART_TRIES = 2                                     # restarts onto one commit that did not take effect, then it asks


def failed_restarts(old: str, new: str) -> int:
    """Restarts from old onto new logged since anything else moved the board: each one left this code running (a
    restart that took effect runs new, and its next restart names another old). 18 Dec: Staging logged 13 restarts
    a0ad67f -> d12ff58, every one failed on a locked log file, and it tried again every 30 min."""
    try:
        lines = LOG.read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0
    n = 0
    for line in reversed(lines):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        ev = e.get("event")
        if ev in ("restart-failed", "held", "waiting", "ready", "restart-gave-up"):
            continue                                  # the same attempts, or a status: they move nothing
        if ev == "restart" and e.get("old") == old and e.get("new") == new:
            n += 1
            continue
        break
    return n


def _restart_card(new: str, why: str) -> None:
    """One need card for a restart that keeps failing: a thread of its own that waits for the user, never a run."""
    text = f"Board couldn't restart onto {new[:8]}: {why}"[:300]
    with store.lock:
        threads = store.state["threads"]
        if any(t.get("selfupdateCard") == new and t.get("status") != "done" for t in threads.values()):
            return
        nums = [int(k[1:]) for k in threads if k[:1] == "T" and k[1:].isdigit()]
        tid = f"T{max(nums or [0]) + 1:02d}"
        threads[tid] = {"id": tid, "title": "Board couldn't restart onto new code", "goal": text, "where": str(REPO),
                        "whereShort": REPO.name, "status": "need", "needs": text, "done": "", "left": "", "now": "",
                        "options": [], "ccid": "", "cwd": str(REPO), "driver": "board", "driverNote": "", "run": "idle",
                        "updated": store.now(), "created": store.now(), "selfupdateCard": new}
    store.save_and_push()


def _restart(new: str, restart: Any) -> None:
    """runs.restart_board, and what it raised in the log: a restart that fails leaves this process running."""
    try:
        _flush_for_update()
        restart()
    except Exception as exc:                          # any failure leaves the old code running
        _s["restartError"] = f"{type(exc).__name__}: {exc}"[:240]
        log({"event": "restart-failed", "old": START, "new": new, "error": _s["restartError"]})
        _set("ready", "the restart failed: " + _s["restartError"])


def restart_now(old: str, new: str, now: float | None = None, why: str = "") -> str:
    global ROLLBACK_SHA
    if store.has_save_problem():
        _set("held", "state persistence is degraded")
        return "held"
    old = START or old
    tries = failed_restarts(old, new)
    if tries >= RESTART_TRIES:
        err = str(_s.get("restartError") or "the board kept running the old code after the restart")
        _s["target"] = new                            # stays this commit: the next look holds again, not settles anew
        _set("held", f"couldn't restart onto {new[:8]} after {tries} tries: {err}. Restart the board by hand", new, True)
        if _s.get("cardFor") != new:
            _s["cardFor"] = new
            log({"event": "restart-gave-up", "old": old, "new": new, "tries": tries, "error": err})
            _restart_card(new, err)
        return "held"
    previous = _rev("refs/tags/lkg-live")
    ROLLBACK_SHA = previous if previous and previous != new and not _git("merge-base", "--is-ancestor", previous, new)[0] else old
    log({"event": "restart", "ts": time.time() if now is None else now, "old": old, "new": new,
         **({"why": why} if why else {})})
    _record_boundary(old, new, "restart", time.time() if now is None else now)
    _set("restarting")
    from . import runs
    threading.Timer(0.5, _restart, args=(new, runs.restart_board)).start()
    return "restarting"


# A unique start identity, even after PID reuse. Health is read-only: only a
# writer in the matching data directory can ask this process to exit.
_INSTANCE = secrets.token_hex(16)
_STOP_TIMEOUT = 30.0


def path_identity(path: pathlib.Path) -> str:
    return hashlib.sha256(os.fsencode(os.path.normcase(str(path.resolve())))).hexdigest()


@functools.lru_cache(maxsize=8)
def _health_path_identity(path: pathlib.Path) -> str:
    """The process's stable directory identity, without filesystem reads on every probe."""
    return path_identity(path)


def _stop_path(pid: int, instance: str) -> pathlib.Path:
    if type(pid) is not int or pid <= 0 or not re.fullmatch("[0-9a-f]{32}", instance):
        raise ValueError("invalid Board process identity")
    return config.DATA / "runtime" / f"update-{config.PORT}-{pid}-{instance}.stop"


def request_stop(pid: int, instance: str) -> None:
    """Wait for this particular Board to acknowledge a synchronous SQLite commit."""
    request = _stop_path(pid, instance)
    request.parent.mkdir(parents=True, exist_ok=True)
    nonce = secrets.token_hex(16)
    ack = request.with_suffix(f".{nonce}.ack")
    deadline = time.monotonic() + _STOP_TIMEOUT
    with request.open("x", encoding="ascii") as out:
        out.write(f"{nonce} {deadline}")
    try:
        while time.monotonic() < deadline and request.exists():
            time.sleep(0.1)
        if not ack.exists():
            raise ValueError("Board did not acknowledge a durable save and stop")
    finally:
        request.unlink(missing_ok=True)
        ack.unlink(missing_ok=True)


def _flush_for_update() -> None:
    # Block newer snapshot generations until this one's commit is confirmed.
    with store.lock:
        if store.has_save_problem():
            raise ValueError("state persistence is degraded")
        store.flush()
        if store.has_save_problem():
            raise ValueError("state persistence is degraded")


def _accept_stop(request: pathlib.Path) -> None:
    from . import peers, runs
    from .core import quiet
    nonce, deadline = request.read_text(encoding="ascii").split()
    if not re.fullmatch("[0-9a-f]{32}", nonce) or not 0 < float(deadline) - time.monotonic() <= _STOP_TIMEOUT:
        raise ValueError("invalid or expired stop request")
    with _lock, runs._restart_lock:
        quiet.RESTARTING.set()
        try:
            if quiet.wait_quiet(10, auto=True):
                raise ValueError("Board is busy")
            with store.lock:
                _flush_for_update()
                if time.monotonic() >= float(deadline):
                    raise ValueError("stop request expired")
                peers.detach_for_restart()
                # Atomic acknowledgement also claims the request. If the
                # client cancelled while we flushed, rename fails and we stay up.
                request.replace(request.with_suffix(f".{nonce}.ack"))
                os._exit(0)
        finally:
            quiet.RESTARTING.clear()


def _watch_stop() -> None:
    from .core import quiet
    quiet.STARTED.wait()
    request = _stop_path(os.getpid(), _INSTANCE)
    while True:
        time.sleep(0.5)
        try:
            if request.is_file() and request.stat().st_size:
                _accept_stop(request)
        except Exception as exc:
            with suppress(OSError):
                request.unlink(missing_ok=True)
            print("update stop refused:", exc, flush=True)


def loop() -> None:
    """The board's own thread for this (a fetch can take seconds: the board's loop of watches doesn't wait for it)."""
    threading.Thread(target=_watch_stop, daemon=True, name="update-stop").start()
    if os.environ.pop("BOARD_SUPERVISED", "") == "1":
        time.sleep(PROBATION)  # the external monitor owns health checks and promotion for this restart
    elif enabled() and _healthy():
        mark_lkg()
    while True:
        time.sleep(30)
        run_once()


def run_once(force: bool = False) -> str:
    effective_mode = mode()
    if effective_mode == "off" or (effective_mode != "auto" and not force):
        return "off"
    if not _lock.acquire(blocking=False):
        return str(_s["state"])
    try:
        due = _s.get("restartDue")
        if due and START and due != START and not busy():
            _s["restartDue"] = ""
            return restart_now(START, due, why="pulled earlier; the restart waited")
        return tick(force=force)
    except Exception as e:                            # never takes the board down
        print("self-update:", type(e).__name__, e, flush=True)
        return "error"
    finally:
        _lock.release()


def _git_safe(*args: str, timeout: float = 10) -> tuple[int, str]:
    try:
        r = subprocess.run(["git", *config.GIT_SAFE, "-C", str(REPO), *args], capture_output=True, text=True,
                           timeout=timeout, encoding="utf-8", errors="replace",
                           creationflags=config.NO_WINDOW if os.name == "nt" else 0)
        out = (r.stdout or "").strip() if r.returncode == 0 else ((r.stderr or "").strip() or (r.stdout or "").strip())
        return r.returncode, out
    except (OSError, subprocess.SubprocessError) as e:
        return 1, type(e).__name__


_health_git_lock = threading.Lock()
# (repo, monotonic time, (folder, branch, dirty), upstream branch, GitHub's commit of the tracked branch): what
# GET /api/health shows of the checkout
_health_git_cache: tuple[str, float, tuple[str, str, bool], str, str] | None = None
_health_refreshing = threading.Event()     # one background refresh at a time


def _read_git_status() -> tuple[str, str, bool]:
    """(HEAD commit, branch, dirty) of the checkout: one `git status` process."""
    rc, out = _git_safe("status", "--porcelain=v2", "--branch", "--untracked-files=no")
    folder = ""
    branch = ""
    dirty = False
    if rc == 0:
        for line in out.splitlines():
            if line.startswith("# branch.oid "):
                oid = line[len("# branch.oid "):].strip()
                if oid and oid != "(initial)":
                    folder = oid
            elif line.startswith("# branch.head "):
                head = line[len("# branch.head "):].strip()
                if head == "(detached)":
                    branch = "HEAD"
                elif head:
                    branch = head
            elif line and not line.startswith("# "):
                dirty = True
        if branch == "HEAD" and not folder:
            branch = ""
    return folder, branch, dirty


def _read_remote_head(upstream: str) -> str:
    """The commit of origin/<tracked branch> as the last fetch left it (GitHub's head as far as the board has seen it)."""
    rc, out = _git_safe("rev-parse", "--verify", "-q", f"origin/{target_branch(upstream)}^{{commit}}")
    return out if rc == 0 else ""


def _refresh_health_git() -> tuple[tuple[str, str, bool], str, str]:
    """Read the checkout's status, upstream and GitHub's head (three git processes) and keep them for GET /api/health."""
    global _health_git_cache
    status = _read_git_status()
    upstream = _upstream_branch()
    remote = _read_remote_head(upstream)
    with _health_git_lock:
        _health_git_cache = (str(REPO), time.monotonic(), status, upstream, remote)
    return status, upstream, remote


def _refresh_health_git_bg() -> None:
    try:
        _refresh_health_git()
    except Exception as e:                    # never takes the board down; the last snapshot stays
        print("health git status:", type(e).__name__, e, flush=True)
    finally:
        _health_refreshing.clear()


def warm_health() -> None:
    """At startup, off the request path: the first GET /api/health finds the checkout's status ready."""
    _health_path_identity(config.HERE)
    _health_path_identity(config.DATA)
    if (REPO / ".git").exists() and not _health_refreshing.is_set():
        _health_refreshing.set()
        threading.Thread(target=_refresh_health_git_bg, daemon=True, name="health-git").start()


def _health_git_status(*, max_age: float = 0.0) -> tuple[tuple[str, str, bool], str | None, str]:
    """The checkout's (folder, branch, dirty), its upstream branch and GitHub's head for GET /api/health.

    max_age 0 reads them now. With max_age > 0 (the HTTP path) no git process runs in the request once a snapshot
    exists: a snapshot older than max_age is answered as it is and read again in the background. On Windows one
    process start costs 0.5-1 s on a busy PC; the old cache also compared .git/index's time, which `git status`
    itself rewrites, so every probe ran git again. The upstream is None when it was not read."""
    if max_age <= 0:
        if not (REPO / ".git").exists():
            return ("", "", False), None, ""
        status = _read_git_status()
        return status, None, _read_remote_head("")
    with _health_git_lock:
        cached = _health_git_cache
    if cached is None and not (REPO / ".git").exists():
        return ("", "", False), None, ""
    if cached is None or cached[0] != str(REPO):
        if _health_refreshing.is_set():          # the startup read is under way: wait for it (once, at startup)
            for _ in range(200):
                time.sleep(0.05)
                with _health_git_lock:
                    cached = _health_git_cache
                if cached is not None and cached[0] == str(REPO):
                    break
        if cached is None or cached[0] != str(REPO):
            return _refresh_health_git()
    # by age only: no file is looked at in the request (each stat hands the GIL over, and waits for it back behind
    # whatever Python work runs)
    if time.monotonic() - cached[1] >= max_age and not _health_refreshing.is_set():
        _health_refreshing.set()
        threading.Thread(target=_refresh_health_git_bg, daemon=True, name="health-git").start()
    return cached[2], cached[3], cached[4]


# Coalesce filesystem reads during bursts of probes. Save faults stay live.
_health_disk: tuple[float, str, dict[str, Any], dict[str, Any]] | None = None


def load_info(cfg: dict[str, Any]) -> dict[str, Any]:
    """What the fleet controller reads (board/fleet_autoscale.py): the 5-minute load per core, the agent runs going,
    the cap for local runs and the launches waiting for a slot. Never waits for store.lock: when it is held, the run
    count is the last one known and the waiting count is left out (unknown)."""
    from . import runs
    out: dict[str, Any] = {"open_runs": runs.local_running_fast()}
    try:
        cap = int(cfg.get("local_runs_max", config.LOCAL_RUNS_MAX))
    except (TypeError, ValueError):
        cap = config.LOCAL_RUNS_MAX
    out["runs_max"] = cap if cap > 0 else config.LOCAL_RUNS_MAX
    if sys.platform != "win32":                  # Windows has no load average: the field stays out (unknown)
        with suppress(OSError):
            out["load_per_core"] = round(os.getloadavg()[1] / (os.cpu_count() or 1), 3)
    if store.lock.acquire(blocking=False):
        try:
            out["queued"] = sum(1 for t in store.state["threads"].values() if t.get("slotWait"))
        finally:
            store.lock.release()
    return out


def health_info(*, max_age: float = 0.0) -> dict[str, Any]:
    """GET /api/health: non-sensitive server health and environment identity for probes and dual-env scripts."""
    (folder, branch, dirty), upstream, remote = _health_git_status(max_age=max_age)
    from . import storage
    global _health_disk
    cached = _health_disk
    now = time.monotonic()
    key = str(config.DATA)
    if cached and cached[1] == key and now - cached[0] < min(max_age, 1.0):
        cfg, pressure = cached[2:]
    else:
        cfg, pressure = config.settings(), storage.health_summary()
        if max_age > 0:
            _health_disk = (now, key, cfg, pressure)
    effective_mode = mode(cfg)
    tracked = target_branch(upstream, cfg)
    wrong = bool(folder) and (mode(cfg) == "auto" or bool(_explicit_branch(cfg))) and branch != tracked
    launch = os.environ.get("BOARD_UPDATE_LAUNCH", "")
    return {
        "ok": True,
        "port": config.PORT,
        "launch": launch if re.fullmatch("[0-9a-f]{32}", launch) else "",
        "revision": START,
        "dataDir": config.DATA.name,
        "pid": os.getpid(),
        "instance": _INSTANCE,
        "checkout": _health_path_identity(config.HERE),
        "dataIdentity": _health_path_identity(config.DATA),
        "running": START[:7],
        "folder": folder[:7],
        "github": remote[:7],
        "branch": branch,
        "branchMismatch": mismatch_text(branch, folder, tracked, running=True) if wrong else "",
        "dirty": dirty,
        "selfUpdateMode": effective_mode,
        "selfUpdateBranch": tracked,
        "selfUpdateState": "off" if effective_mode == "off" else _s["state"],
        "saveProblem": store.has_save_problem(),
        "pageFromDisk": os.environ.get("BOARD_PAGE_FROM_DISK") == "1",
        "canary": bool(store.CANARY),
        "storage": dict(pressure),
        **load_info(cfg),
    }


def view() -> dict[str, Any]:
    """GET /api/update: the commit the board runs, the folder's, and what the next update waits for."""
    from . import watchdog
    from .plugins.core.orchestration import orch
    folder, effective_mode = _rev("HEAD"), mode()
    off = effective_mode == "off"
    why = "turned off" if off else _s["why"]
    return {"running": START[:7], "folder": folder[:7], "branch": target_branch(),
            "state": "off" if off else _s["state"], "why": why,
            "target": str(_s.get("target") or "")[:7], "enabled": effective_mode == "auto",
            "saveProblem": store.save_problem(),     # state.json or board.db fault: the page's header says so
            "saveFault": store.save_fault_view(),
            "watches": orch.watch_health(),
            "watchdog": watchdog.health()}


def _prepare_update(revision: str) -> None:
    """Check the exact incoming tree and locked runtime without changing the live installation."""
    with tempfile.TemporaryDirectory(prefix="board-prepare-") as tmp:
        tree = pathlib.Path(tmp) / "candidate"
        rc, error = _git_safe("worktree", "add", "--detach", str(tree), revision, timeout=120)
        if rc:
            raise ValueError(error)
        try:
            env = dict(os.environ, UV_PROJECT_ENVIRONMENT=str(tree / ".venv"))
            subprocess.run(["uv", "sync", "--locked", "--quiet"], cwd=tree, env=env, check=True, timeout=300)
            python = tree / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            subprocess.run([str(python), "-I", "-m", "compileall", "-q", "server.py", "board"],
                           cwd=tree, check=True, timeout=120)
            if shutil.which("node"):
                subprocess.run(["node", "--check", "static/board.js"], cwd=tree, check=True, timeout=60)
        finally:
            _git_safe("worktree", "remove", "--force", str(tree), timeout=120)


def _update_identity(revision: str, launch: str = "", *, cleanup: bool = False) -> str:
    try:
        body, _ = _get(config.PORT, "/api/health", time.monotonic() + 3)
    except ConnectionRefusedError:
        return "stopped"
    info = json.loads(body)
    if not isinstance(info, dict) or (not cleanup and info.get("ok") is not True) or info.get("canary") is not False or (
        info.get("port") != config.PORT or info.get("revision") != revision
        or info.get("checkout") != path_identity(config.HERE) or info.get("dataIdentity") != path_identity(config.DATA)
        or (launch and info.get("launch") != launch)
    ):
        raise ValueError("unexpected listener or Board instance")
    if info.get("saveProblem") is not False:
        raise ValueError("board.db may be unreadable: state persistence is degraded or unknown")
    pid, instance = info.get("pid"), info.get("instance")
    if type(pid) is not int or pid <= 0 or not isinstance(instance, str) or not re.fullmatch("[0-9a-f]{32}", instance):
        raise ValueError("unknown process identity")
    return f"{pid}-{instance}"


def updater_cli() -> None:
    """Shared updater protocol. Only the matching Board can acknowledge and exit."""
    action, revision, *args = sys.argv[1:]
    try:
        if action == "prepare":
            _prepare_update(revision)
            return
        launch = args[0] if action in ("healthy", "cleanup") else ""
        identity = _update_identity(revision, launch, cleanup=action == "cleanup")
        if action == "probe":
            print(identity)
            return
        if action == "healthy":
            if identity == "stopped":
                raise SystemExit(1)
            return
        if action not in ("stop", "cleanup") or (action == "stop" and identity != args[0]):
            raise ValueError("Board process changed during update")
        if identity != "stopped":
            pid, instance = identity.split("-")
            request_stop(int(pid), instance)
            deadline = time.monotonic() + 10
            while (remaining := deadline - time.monotonic()) > 0:
                try:
                    # Windows can take about two seconds to refuse a loopback connection.
                    with socket.create_connection(("127.0.0.1", config.PORT), timeout=min(3, remaining)):
                        time.sleep(0.1)
                except ConnectionRefusedError:
                    return
                except TimeoutError:
                    continue
            raise ValueError("port still occupied after acknowledged stop")
    except (OSError, ValueError, http.client.HTTPException, subprocess.SubprocessError) as exc:
        raise SystemExit(f"update-board: {exc}") from exc
