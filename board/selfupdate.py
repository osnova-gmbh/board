"""The board keeps itself current: after pull requests merge to main, its folder is fast-forwarded and the board restarts
through its own restart path, so new Python code loads. The page is served from the last commit (board/pagefiles.py),
so a change to static/ alone needs no restart.

Nothing here disrupts the user:
- only a fast-forward (git pull --ff-only), only on main with a clean working tree; never a merge or a reset;
- updates are batched: new commits settle a few minutes first (a burst of merges is one update), and updates are at
  least MIN_GAP apart;
- never while the user is active on the page (QUIET after the last click or key): the page shows a quiet "update
  ready" instead. A card waiting, a decision being made or a run without a process id never holds it: they are in
  the state and come back after the restart (runs.restart_notes, 13 Dec T460);
- an update whose policy check gives another policy.signature() than the running code would make the first start
  decide every waiting thread again (decisions.policy_changed): it is held for the user ("update now" in the menu);
- an update whose commits touch the code that decides who may do what (AUTHORITY_FILES: web.py, grants.py, useronly.py,
  policy.py, permissions.py) is an authority fix: "update when quiet" is the wrong priority for it, since until it is
  in force the board runs the old rule. It skips the settle time and the gap between updates, and the user's activity
  holds it for AUTHORITY_WAIT (10 minutes from when it was first seen) at most; what is mid-flight (a decision, a
  card, a run without a pid) never holds it, as for every update: it comes back after the restart. The board
  raises it as an event to the orchestrator, once per commit,
  and the page says it on the orchestrator's row, with the reason an update is held or waiting;
- main's own checks must not be red on the new commit (when gh can tell).

Every update, and every hold with its reason, is logged in data/updates.jsonl. BOARD_SELF_UPDATE=0 turns it off. A board with its own
BOARD_DATA leaves its folder alone (BOARD_SELF_UPDATE=1 turns it on there)."""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

from . import config, store

REPO: pathlib.Path = config.HERE                     # tests point this at a throwaway clone
LOG: pathlib.Path = config.DATA / "updates.jsonl"
BRANCH = "main"
CHECK_EVERY = float(os.environ.get("BOARD_UPDATE_CHECK_S") or 300)     # s between looks at origin/main
SETTLE = float(os.environ.get("BOARD_UPDATE_SETTLE_S") or 180)         # s after main last moved: a burst is one update
MIN_GAP = float(os.environ.get("BOARD_UPDATE_GAP_S") or 1800)          # s between two updates
QUIET = float(os.environ.get("BOARD_UPDATE_QUIET_S") or 180)           # s without a click or key on the page
AUTHORITY_WAIT = float(os.environ.get("BOARD_UPDATE_AUTHORITY_WAIT_S") or 600)   # s an authority fix may wait for the user
AUTHORITY_FILES = ("web.py", "grants.py", "useronly.py", "policy.py", "permissions.py")   # in board/
# a change only to these needs no restart: the page is served from the last commit, docs and tests aren't loaded
NO_RESTART = ("static/", "docs/", "tests/", ".github/")

# The Settings page may change the four times (board-settings.json "self_update": check_min, settle_min, gap_min,
# quiet_min), read fresh at every look; an environment variable above, when set, wins (the tests, a second board).
TIMINGS = {"CHECK_EVERY": ("check_min", "BOARD_UPDATE_CHECK_S"), "SETTLE": ("settle_min", "BOARD_UPDATE_SETTLE_S"),
           "MIN_GAP": ("gap_min", "BOARD_UPDATE_GAP_S"), "QUIET": ("quiet_min", "BOARD_UPDATE_QUIET_S")}


def timing(name: str) -> float:
    """One of the times in seconds: the setting's minutes when set and no environment variable is, else the module's."""
    key, env = TIMINGS[name]
    base = float(globals()[name])
    if os.environ.get(env):
        return base
    s = config.setting("self_update", {})
    v = s.get(key) if isinstance(s, dict) else None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
        return base
    return float(v) * 60


_lock = threading.Lock()
_last_active = 0.0                                   # time.time() of the page's last click or key (seen())
_s: dict[str, Any] = {"checked": 0.0, "target": "", "seenAt": 0.0, "state": "current", "why": "", "logged": "",
                      "busy": False, "authority": [], "behind": 0, "mainAhead": 0, "raised": ""}


def enabled() -> bool:
    """On for the board that keeps its data in its own folder's data/ (the one the user works with). A second board
    started from the same folder with its own BOARD_DATA (a test, a replay) never moves that folder: it fast-forwarded
    the live board's folder and logged it in its own data, while the live board went on with its old code (13 Dec).
    BOARD_SELF_UPDATE=1 turns it on for such a board, 0 off for any."""
    flag = os.environ.get("BOARD_SELF_UPDATE", "")
    if flag in ("0", "1"):
        return flag == "1"
    try:
        return config.DATA.resolve() == (config.HERE / "data").resolve()
    except OSError:
        return False


def _git(*args: str, timeout: float = 60) -> tuple[int, str]:
    try:
        r = subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True, timeout=timeout,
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
        (tmp / "policy.py").write_text(src + "\n", encoding="utf-8")
        env = dict(os.environ, BOARD_HOME=str(config.HERE))
        code = "import sys; sys.path.insert(0, sys.argv[1]); import policy; print(policy.signature())"
        r = subprocess.run([sys.executable, "-I", "-c", code, str(tmp)], capture_output=True, text=True, timeout=60,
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
    """"red", "pending", "unknown" or "" (passed) for main's own checks on that commit. "" also where nobody can
    ask (no gh, an origin that isn't on GitHub). "unknown": gh gave no answer (GitHub's limit, no network): a commit
    nobody vouched for is not taken (13 Dec: taken during a limit, it turned red a few minutes later)."""
    if not shutil.which("gh") or not on_github():
        return ""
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
    """main's recent push runs by commit (one gh call for all of them), or None when gh can't tell."""
    if not shutil.which("gh"):
        return None
    from . import ghcalls
    got = ghcalls.json_call("selfupdate", ["run", "list", "--branch", BRANCH, "--event", "push", "--limit", "40",
                                           "--json", "headSha,status,conclusion"], cwd=str(REPO), timeout=30, ttl=60)
    if not isinstance(got, list):
        return None
    by: dict[str, list[dict[str, Any]]] = {}
    for x in got:
        if isinstance(x, dict) and x.get("headSha"):
            by.setdefault(str(x["headSha"]), []).append(x)
    return by


def main_green(commit: str) -> bool:
    """main's checks ran on that commit and passed (a cancelled run, superseded by a newer merge, is no pass)."""
    runs = (main_runs() or {}).get(commit) or []
    return bool(runs) and all(x.get("status") == "completed" for x in runs)         and any(x.get("conclusion") == "success" for x in runs)         and not any(x.get("conclusion") in ("failure", "timed_out") for x in runs)


def newest_green(head: str, tip: str, most: int = 30) -> str:
    """The newest commit on main after the folder's whose checks passed, "" if none. While merges come in all day,
    main's tip is nearly always still being checked (or its run was cancelled by the next merge's): waiting for a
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


def authority_files(old: str, new: str) -> list[str]:
    """The authority files (AUTHORITY_FILES) the commits old..new change."""
    rc, out = _git("diff", "--name-only", old, new, timeout=20)
    if rc != 0:
        return []
    return [f for f in out.splitlines() if f.startswith("board/") and f[len("board/"):] in AUTHORITY_FILES]


def commits_ahead(old: str, new: str) -> int:
    rc, out = _git("rev-list", "--count", f"{old}..{new}", timeout=20)
    return int(out) if rc == 0 and out.isdigit() else 0


def raise_event(target: str, files: list[str], state: str, why: str) -> None:
    """Tell the orchestrator once per commit that an update with authority code is not in force (a board event)."""
    key = target
    if not files or _s.get("raised") == key:
        return
    _s["raised"] = key
    from . import events
    wait = int(AUTHORITY_WAIT // 60)
    events.record_event("ORCH", "update", f"update {target[:7]} changes {', '.join(f[6:] for f in files)} and is {state}: {why}. "
                        f"The running board keeps the old rule until it is in; it may wait for the user at most {wait} min",
                        "now")


def busy() -> list[str]:
    """What is under way that comes back after the restart (runs.restart_notes): shown with the update, never a reason
    to hold it (13 Dec, T460). Only the user's own activity on the page (QUIET) makes an update wait."""
    from . import runs                                # runs imports most of the board
    return runs.restart_notes()


def _set(state: str, why: str = "", target: str = "", log_it: bool = False, **extra: Any) -> None:
    """The status the page shows; a hold is logged once per (target, reason). A held update with authority code is
    raised to the orchestrator (once per commit)."""
    _s["state"], _s["why"] = state, why
    if state in ("held", "waiting") and target and _s["authority"]:
        raise_event(target, _s["authority"], state, why)
    key = f"{target}|{state}|{why}"
    if log_it and _s.get("logged") != key:
        _s["logged"] = key
        log({"event": state, "old": _rev("HEAD"), "new": target, "why": why, **extra})


def _track(target: str, now: float) -> None:
    """The commit a hold is about is the page's target from the first look (a hold before the checks used to show none)."""
    if target != _s["target"]:
        _s["target"], _s["seenAt"] = target, now


def tick(now: float | None = None, force: bool = False) -> str:
    """One look: fetch main, and apply what came when nothing stands in the way. Returns the state it left."""
    now = time.time() if now is None else now
    fetch = force or now - _s["checked"] >= timing("CHECK_EVERY")
    if not fetch and not _s["target"]:
        return str(_s["state"])                       # nothing pending: the next look fetches
    rc, branch = _git("symbolic-ref", "--short", "-q", "HEAD", timeout=10)
    if rc != 0 or branch != BRANCH:
        _set("off", f"the board's folder is on {branch or 'no branch'}, not {BRANCH}")
        return "off"
    if fetch:
        _s["checked"] = now
        # into main's own remote ref, and no FETCH_HEAD: another git command in the folder may write that file at
        # the same moment (13 Dec: "Cannot fast-forward to multiple branches")
        rc, _out = _git("fetch", "-q", "--no-write-fetch-head", "origin",
                        f"+refs/heads/{BRANCH}:refs/remotes/origin/{BRANCH}")
        if rc != 0:
            _set("waiting", "main could not be fetched")
            return "waiting"
    head, target = _rev("HEAD"), _rev(f"origin/{BRANCH}")
    if not head or not target:
        _set("waiting", "git could not name the folder's commit or main's")
        return "waiting"
    # the code that runs is START's: the folder may have moved without a restart (a pull by hand, or a pull that
    # reached main but reported an error), and then the Python that came with it still waits to be loaded
    running = START if START and _git("merge-base", "--is-ancestor", START, head, timeout=10)[0] == 0 else head
    # what is not in force is measured against the code that runs, not the folder: an authority commit the folder
    # already holds (pulled, restart waiting) is as much "not in force" as one still on origin
    _s["authority"] = authority_files(running, target) if running != target else []
    _s["behind"] = _s["mainAhead"] = commits_ahead(running, target) if running != target else 0
    if head == target and (running == head or not needs_restart(running, head)):
        _s["target"] = ""
        _set("current")
        return "current"
    rc, _ = _git("merge-base", "--is-ancestor", head, target, timeout=10)
    if rc != 0:
        _track(target, now)
        _set("held", "the board's folder has commits main doesn't: only a fast-forward is done", target, True)
        return "held"
    rc, dirty = _git("status", "--porcelain", "--untracked-files=no", timeout=20)
    if rc != 0 or dirty:
        _track(target, now)
        _set("held", "the board's folder has uncommitted changes", target, True)
        return "held"
    checks = main_checks(target) if head != target else ""
    if checks and not force:
        green = newest_green(head, target)            # an older commit of main that passed is still an update
        if green:
            target = green
        elif running != head and needs_restart(running, head):
            # nothing newer of main passed yet, but the folder already has code the board doesn't run (pulled by
            # hand, or by an earlier update whose restart waited): load that now (13 Dec: the folder held a green
            # commit for an hour while the board waited for main's tip)
            target = head
        else:
            if target != _s["target"]:
                _s["target"], _s["seenAt"] = target, now   # looked at again each round, not only at the next fetch
            if checks == "red":
                _set("held", "main's checks are red on the new commit", target, True)
                return "held"
            _set("waiting", "GitHub can't say right now whether main's checks passed" if checks == "unknown"
                 else "main's checks are still running on the new commit", target)
            return "waiting"
    if target != _s["target"]:                        # settles per commit to take, not per move of main's tip
        _s["target"], _s["seenAt"] = target, now
    # the files the commit actually taken changes (an older green commit may replace main's tip above)
    _s["authority"] = authority_files(running, target) if running != target else []
    _s["behind"] = commits_ahead(running, target) if running != target else 0   # the commit taken; mainAhead is main's tip
    restart = needs_restart(running, target)
    if restart and not force:
        old_sig, new_sig = signatures(running, target)
        if not old_sig or not new_sig or old_sig != new_sig:
            _set("held", "the new code reads the policy differently: its first start decides every waiting thread "
                         "again. Update when you choose (board settings, update now)", target, True,
                 sig_old=old_sig, sig_new=new_sig)
            return "held"
    if not force:
        auth = _s["authority"]
        if auth:                                      # an authority fix jumps the queue: no settle, no gap
            raise_event(target, auth, "waiting", "not applied yet")
        elif now - _s["seenAt"] < timing("SETTLE"):
            _set("ready", "main moved a moment ago: waiting for more merges")
            return "ready"
        elif now - last_applied() < timing("MIN_GAP"):
            _set("ready", f"updates are at least {int(timing('MIN_GAP') // 60)} min apart")
            return "ready"
        if now - _last_active < timing("QUIET") and not (auth and now - _s["seenAt"] >= AUTHORITY_WAIT):
            if auth:
                left = max(0, int((AUTHORITY_WAIT - (now - _s["seenAt"])) // 60) + 1)
                _set("ready", f"you are using the page. This update changes who may do what, so it waits for you "
                              f"at most {int(AUTHORITY_WAIT // 60)} min ({left} min left)")
            else:
                _set("ready", "you are using the page: it updates once you leave it a while")
            return "ready"
    if head == target:                                # nothing to pull: only the restart that loads the code
        _s["target"], _s["logged"] = "", ""
        return restart_now(running, head, now, "the folder is newer than the code that runs")
    return apply(head, target, restart, now, force)


def apply(head: str, target: str, restart: bool, now: float, force: bool) -> str:
    # the fetched commit itself, fast-forward only: a second pull would read FETCH_HEAD, which another git command
    # in the same folder may be writing at that moment ("Cannot fast-forward to multiple branches", 13 Dec)
    rc, out = _git("merge", "--ff-only", "-q", target, timeout=120)
    new = _rev("HEAD")
    if new != target:                                 # judged by where the folder is, not by git's exit code
        # not held for the user: a failure like this passes (another git command at the same moment), so the next
        # look tries again; the page shows it meanwhile
        _set("failed", "the fast-forward failed, tried again at the next look: " + out[:200], target, True)
        return "failed"
    log({"event": "applied", "ts": now, "old": head, "new": new, "restart": restart, "by": "you" if force else "board",
         **({"note": "git reported an error, but the folder reached the new commit: " + out[:200]} if rc != 0 else {})})
    _s["target"], _s["logged"] = "", ""
    if not restart:
        _set("current")
        return "current"
    return restart_now(START or head, new, now)


def restart_now(old: str, new: str, now: float | None = None, why: str = "") -> str:
    from . import runs
    kept = busy()
    log({"event": "restart", "ts": time.time() if now is None else now, "old": START or old, "new": new,
         **({"why": why} if why else {}), **({"kept": kept} if kept else {})})
    _set("restarting")
    threading.Timer(0.5, runs.restart_board).start()
    return "restarting"


def loop() -> None:
    """The board's own thread for this (a fetch can take seconds: the board's loop of watches doesn't wait for it)."""
    while True:
        time.sleep(30)
        run_once()


def run_once(force: bool = False) -> str:
    if not enabled() and not force:
        return "off"
    if not _lock.acquire(blocking=False):
        return str(_s["state"])
    try:
        due = _s.get("restartDue")
        if due and START and due != START:
            _s["restartDue"] = ""
            return restart_now(START, due, why="pulled earlier; the restart waited")
        return tick(force=force)
    except Exception as e:                            # never takes the board down
        print("self-update:", type(e).__name__, e, flush=True)
        return "error"
    finally:
        _lock.release()


def view() -> dict[str, Any]:
    """GET /api/update: the commit the board runs, the folder's, and what the next update waits for."""
    folder, on = _rev("HEAD"), enabled()
    why = _s["why"] if on else ("turned off (BOARD_SELF_UPDATE=0)" if os.environ.get("BOARD_SELF_UPDATE") == "0"
                                else "this board keeps its data outside its folder, so it leaves the folder alone")
    return {"running": START[:7], "folder": folder[:7], "state": _s["state"] if on else "off", "why": why,
            "target": str(_s.get("target") or "")[:7], "enabled": on,
            "behind": int(_s.get("behind") or 0) if on else 0,          # commits from the running code to the target
            "mainAhead": int(_s.get("mainAhead") or 0) if on else 0,    # commits from the running code to main's tip
            "authority": [f[6:] for f in (_s.get("authority") or [])] if on else [],
            "authorityWaitMin": int(AUTHORITY_WAIT // 60),
            "saveProblem": store.save_problem()}     # state.json can't be saved: the page's header says so
