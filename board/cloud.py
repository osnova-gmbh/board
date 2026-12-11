"""Threads that run in the cloud: the user's "run in the cloud" for a Claude thread (cloud_runner.py does the run).

A cloud thread's runs go to one Claude Code cloud session on claude.ai, made with every repository the thread needs:
the GitHub repository of its folder, and any others the user names. Its first cloud run is told where the thread
stands. What the board can't do for a cloud run: show its permission questions (they are asked on claude.ai) or stop
the session itself (stop only stops watching it; the next message goes into the same session).
"""
import re
import subprocess
from typing import Any

from . import config, ownbranches, status, store

ENV_ID = "env_01PrfCEs3aMLR9pYArJu2M9q"          # the account's default cloud environment (Anthropic's cloud)
MODEL = "claude-opus-5-5"                        # what a local Claude run of the board uses when the thread names none
LEGACY = "claude-sonnet-5-5"                     # the model of a session made before the board noted it (11 Dec)
ALIASES = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5", "haiku": "claude-haiku-5-5", "fable": "claude-fable-5-2"}
GITHUB = re.compile(r"github\.com[:/]([\w.-]+)/([\w.-]+?)(?:\.git)?/?$")


def github_url(remote: str) -> str:
    """https://github.com/owner/repo for a GitHub remote (https or ssh) or a bare owner/repo, else ''."""
    remote = (remote or "").strip()
    if re.fullmatch(r"[A-Za-z0-9][\w.-]{0,99}/[\w.-]{1,100}", remote):
        remote = "https://github.com/" + remote
    m = GITHUB.search(remote)
    return f"https://github.com/{m.group(1)}/{m.group(2)}" if m else ""


def _git(cwd: str, *args: str) -> str:
    try:
        p = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=15,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return p.stdout.strip() if p.returncode == 0 else ""


def repos(t: dict[str, Any]) -> list[str]:
    """Every repository the thread's cloud session gets: its folder's own first, then the user's extra ones."""
    own = github_url(_git(str(t.get("cwd") or ""), "remote", "get-url", "origin")) if t.get("cwd") else ""
    extra = [github_url(u) or u for u in (t.get("cloudRepos") or [])]
    return list(dict.fromkeys(u for u in [own, *extra] if u))


def handover(tid: str, t: dict[str, Any]) -> str:
    """The first cloud run's start: what the thread is and where it stands (the PC's files are out of its reach)."""
    cwd = str(t.get("cwd") or "")
    # the folder's checked-out branch only when the thread made it: a thread working in a worktree of that folder
    # leaves the folder on some other branch, which must never be named as its own (11 Dec: T118 was told one)
    current = _git(cwd, "branch", "--show-current") if cwd else ""
    own = sorted(ownbranches.of(tid))
    where = (f"Branch: {current} (check it out; its work so far is pushed there)" if current in own else
             "Branches this thread made (its work so far is pushed there): " + ", ".join(own[:8]) if own else "")
    with store.lock:
        last = next((m for m in reversed(store.state["messages"])
                     if m["thread"] == tid and m.get("answer") and not m.get("review")), None)
    before = (f"Until now it ran in an earlier cloud session ({t.get('cloudUrl') or t.get('cloudSid')}) on another "
              "model; from now on it runs here." if t.get("cloudSid") else
              "Until now it ran on the user's PC; from now on it runs here, in the cloud.")
    parts = [f"You continue board thread {tid}: {t.get('title', '')}. {before} Its repositories are cloned in this "
             "session.",
             where,
             "ORIGINAL TASK (the thread's first message):\n" + (status.first_task(tid) or "(none recorded)"),
             "WHERE IT STANDS (its last answer):\n" + (last["answer"][-3000:] if last else "(no answer yet)"),
             "Files on the user's PC (paths like C:\\...) are out of reach here: work from the repositories. Commit "
             "and push your work to the branch; one pull request per task, left open, never merged."]
    return "\n\n".join(p for p in parts if p)


def set_cloud(tid: str, on: bool, extra: list[str] | None = None, pick: str | None = None,
              while_running: bool = False) -> str:
    """The user's "run in the cloud" / "run on this PC" for an idle Claude thread. '' when done, else why not.
    Under the lock."""
    t = store.state["threads"].get(tid)
    if not t or tid == "ORCH":
        return "unknown thread"
    if t.get("kind") in ("probe", "review"):
        return "only a work thread runs in the cloud"
    running = tid in store.procs or t.get("run") == "running"
    already = on and bool(t.get("cloud"))          # in the cloud already: a new model or repository counts from its next run
    if running and not already and not (while_running and on):
        return "it's working; change where it runs when this run has finished"
    if running and not already:
        # an agent moving its thread while it runs (the user asked it to): what this run works on goes to the cloud
        # session again once the run ends (runs.read_run)
        m = next((m for m in store.state["messages"] if m["thread"] == tid and m["state"] == "running"), None)
        if m:
            m["toCloud"] = True
    if on and (t.get("engine") or "claude") != "claude":
        return "a cloud session runs Claude: move the thread to claude first"
    if pick and not spelled(pick):
        return "not a Claude model: " + str(pick)[:40] + " (opus, sonnet, haiku or a claude-… id)"
    if extra is not None:
        bad = [u for u in extra if not github_url(u)]
        if bad:
            return "not a GitHub repository: " + ", ".join(bad[:3])
        t["cloudRepos"] = [github_url(u) for u in extra]
    if on:
        t["cloud"] = True
        if pick:
            t["cloudPick"] = spelled(pick)
    else:
        for k in ("cloud", "cloudSid", "cloudUrl", "cloudTrigger", "cloudModel", "cloudPick"):
            t.pop(k, None)                      # back on this PC; turning the cloud on again starts a new session
    store.log_decision({"thread": tid, "decision": "cloud", "on": on, "source": "user"})
    return ""


def spelled(m: Any) -> str:
    """A model name as the cloud takes it (opus, sonnet, haiku, fable spelled out), or '' when it names no Claude model."""
    m = str(m or "").strip().lower()
    return ALIASES.get(m) or (m if re.fullmatch(r"claude-[a-z0-9.-]{1,60}", m) else "")


def model(t: dict[str, Any]) -> str:
    """The model of the thread's cloud session: the one the user picked for the cloud, else the thread's own, else Opus."""
    return spelled(t.get("cloudPick")) or spelled(t.get("model")) or MODEL


def session(t: dict[str, Any]) -> str:
    """The cloud session the next run goes into, or '' for a new one. A session keeps the model it was made with
    (a message can't change it), so a thread whose model differs from its session's gets a new session."""
    return str(t.get("cloudSid") or "") if (t.get("cloudModel") or LEGACY) == model(t) else ""


# A cloud turn that ends on a background wait (Monitor, a background command) reads to the board as a finished
# answer, and the orchestrator then nudged the thread every minute (11 Dec: T114 and T116, about 40 nudges each
# while CI ran). Every message to a cloud session says so.
WAIT_RULE = ("(board: in this session wait in the foreground, inside this turn: `gh pr checks <n> --watch` or a "
             "sleep loop in one Bash call of up to 10 minutes, repeated. Never end the turn on Monitor or a background "
             "command: the board reads an ended turn as your answer.)")


# A cloud session that runs out (the account's limit) can't hand its conversation or its unpushed files to anyone:
# the board then continues the thread on this PC from the pushed branch (continuity.failover). So every message says
# to push the work in progress at every report: a cut-off session loses at most its last step.
PUSH_RULE = ("(board: at every report, and before any long wait, commit your work in progress and push it to the "
             "thread's branch, even when it isn't finished: if this session is cut off, the work continues from that "
             "branch. Never push to main.)")


def run_config(tid: str, t: dict[str, Any], text: str) -> dict[str, Any]:
    """What cloud_runner.py gets for one run."""
    return {"claude": config.CLAUDE, "name": f"board {tid}: {t.get('title', '')}", "repos": repos(t),
            "model": model(t), "env_id": ENV_ID, "text": f"{text}\n\n{WAIT_RULE}\n\n{PUSH_RULE}", "session": session(t),
            "poll": 45}
