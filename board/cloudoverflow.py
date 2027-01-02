"""Cloud overflow: a cloud thread's launch goes to the user's other subscription cloud when its own one is full.

Claude's cloud refuses new tasks at roughly 25 running per account ("Too many tasks at once"; refusals start at 15-17)
while Codex cloud may sit idle. So:
  before a start  a Claude cloud thread that needs a new session (a new thread, or one whose session can't be reused)
                  starts on Codex cloud instead when the board already counts about `at` Claude cloud runs going;
  after a run     a Claude cloud run the cloud refused as busy before its task began (cloud_runner.py ends at once with
                  OVERFLOW_TEXT when run.json says "overflow") starts again on Codex cloud; and in reverse, a thread
                  that overflowed to Codex cloud whose run could not launch (no session ever started: e.g. no Codex
                  GitHub App on the repository's org, no environment for it) or whose Codex account is out goes back
                  to Claude cloud. (A thread on Codex cloud by itself follows the user's continuity order.)
Either way the thread takes the whole hand-over (continuity.handover_note, plus the cloud's own first-run handover,
because the other cloud's session is new). A Codex launch error marks the repository unreachable on Codex for HOLD_SECS,
and the thread itself is not overflowed again for HOLD_SECS: it waits on its cloud as before, never ping-pongs.
A thread whose run is going, or that started its task, is never moved, and none goes to an engine the user's continuity
order leaves out.

Where a full Claude cloud sends a thread is the priority "claude:cloud -> claude:local -> codex" (`order`): the local
Claude CLI on this host comes before Codex when it is installed, signed in, its account is not out, and the host has
headroom (fewer local runs going than the local cap, free memory over its floor). Codex is the third choice, taken when
the local step is not ready. A thread that moved to local Claude is a local thread from then on.

board-settings.json "cloud_overflow": {"enabled": true, "at": 25, "order": ["claude:cloud", "claude:local", "codex"]}
(false or {"enabled": false} turns it off; leaving "claude:local" out of the order keeps the Codex-only overflow)."""
import os
import pathlib
import re
import time
from typing import Any

from . import cloud, config, store
from .engines.caps import CLAUDE, CODEX

AT = 25                         # Claude cloud runs going at once from which a new session starts on Codex instead
HOLD_SECS = 6 * 3600            # after a fall-back: no overflow for the thread, no Codex for the repository
BUSY = re.compile(r"(?i)too many tasks")
BUSY_KIND = "busy"              # msg["account"] of a run Claude's cloud refused as full: no failure of the engine
OTHER = {CLAUDE: CODEX, CODEX: CLAUDE}      # only the two subscription clouds: never Pi, never this PC
CODEX_OUT = ("limit", "quota", "auth", "capacity")
LOCAL = "claude:local"
STEPS = ("claude:cloud", LOCAL, CODEX)
ORDER = STEPS                   # default priority; the first step is the cloud the thread is on
LOCAL_SPARE = 1                 # local slots always left free on this host for the board's other work


def settings() -> dict[str, Any]:
    s = config.setting("cloud_overflow", {})
    if isinstance(s, bool):
        return {"enabled": s}
    return s if isinstance(s, dict) else {}


def enabled() -> bool:
    return settings().get("enabled", True) is not False


def at() -> int:
    n = settings().get("at", AT)
    return n if type(n) is int and n > 0 else AT


def order() -> list[str]:
    """The overflow priority from the settings: known steps only, each once, Claude cloud always first."""
    raw = settings().get("order", ORDER)
    if not isinstance(raw, (list, tuple)):
        return list(ORDER)
    rest = [x for x in raw if x in STEPS and x != STEPS[0]]
    return [STEPS[0], *dict.fromkeys(rest)]


def _signed_in() -> bool:
    """The local Claude CLI has credentials to use (an API key, an OAuth token or its login file)."""
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return True
    home = os.environ.get("CLAUDE_CONFIG_DIR") or str(pathlib.Path.home() / ".claude")
    return (pathlib.Path(home) / ".credentials.json").is_file()


def local_ready(but: str = "") -> bool:
    """A local Claude run may take a thread of a full Claude cloud now: the CLI is installed and signed in, the Claude
    account is not out, and this host has headroom (a free local slot beyond LOCAL_SPARE, free memory over its floor).
    Never blocks: reads files and /proc. Takes the lock itself, only to read state."""
    from . import agents, continuity, runs
    if LOCAL not in order() or agents.engine_missing(CLAUDE) or not _signed_in():
        return False
    with store.lock:
        if continuity.is_out(CLAUDE):
            return False
        n, cap = runs.local_running(but=but), runs.local_cap()
    return n < cap - LOCAL_SPARE and not runs.memory_short()


def next_step(t: dict[str, Any], codex_ready: bool, local_ok: bool, repo: str = "", blocked: bool = False) -> str:
    """Where a Claude cloud thread goes when its cloud is full: "claude:local", "codex" or "" (nowhere: it waits).
    Follows `order`; a step that is not ready is skipped, so Codex is taken only when local Claude is not."""
    for step in order()[1:]:
        if step == LOCAL and local_ok:
            return step
        if step == CODEX and codex_ready and not blocked:
            return step
    return ""


def _blocked() -> dict[str, Any]:
    return store.state.setdefault("cloudOverflow", {}).setdefault("codexUnreachable", {})


def _stamp(secs: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(secs))


def repo_of(t: dict[str, Any]) -> str:
    """The thread's own repository as its cloud session gets it ('' without one). Runs git: outside the lock."""
    rs = cloud.repos(t) if t.get("cwd") else []
    return rs[0] if rs else ""


def repo_blocked(repo: str, now: float | None = None) -> bool:
    """This repository could not be reached on Codex cloud lately. Under the lock."""
    return bool(repo) and store.ts(str(_blocked().get(repo) or "")) > (time.time() if now is None else now)


def held(t: dict[str, Any], now: float | None = None) -> bool:
    return store.ts(str(t.get("overflowHold") or "")) > (time.time() if now is None else now)


def busy_refusal(t: dict[str, Any], final: str | None) -> bool:
    """The Claude cloud run ended because the cloud refused it as full ("Too many tasks at once")."""
    return bool(t.get("cloud")) and cloud.provider(t) == CLAUDE and bool(BUSY.search(" ".join(str(final or "").split())))


def eligible(tid: str, t: dict[str, Any]) -> bool:
    """A cloud thread that may go to the other cloud at all (whether it should is the caller's). Under the lock."""
    if not enabled() or tid == "ORCH" or not t.get("cloud") or t.get("status") == "done":
        return False
    if t.get("hold") or t.get("adoptedPr") or t.get("kind") in ("probe", "review") or held(t):
        return False
    from . import continuity            # (continuity imports cloud, which this module imports)
    order = continuity.order("work") if continuity.enabled() else []
    to = OTHER.get(cloud.provider(t))
    if not to or (order and to not in order):
        return False                     # no other cloud, or one the user left out of the order: it gets no work
    if continuity._kept_for_supervision(to, "work"):
        return False                     # the other cloud is the supervisor past its reserve: no overflow onto it
    if cloud.provider(t) == CLAUDE and t.get("cloudSkills"):
        return False                     # skill plugins come with Claude's cloud environment only
    return True


def running(provider: str, but: str = "") -> int:
    """Cloud runs of this provider going now (the board holds their process, or the state names one). Under the lock."""
    n = 0
    for tid, t in store.state["threads"].items():
        if tid == but or not t.get("cloud") or cloud.provider(t) != provider:
            continue
        if tid in store.procs or t.get("run") == "running":
            n += 1
    return n


def allowed(tid: str, t: dict[str, Any]) -> bool:
    """For run.json: a Claude cloud run may end at the first busy refusal so the board takes it to Codex cloud.
    (Reads git outside the lock: the thread's repository.)"""
    if not eligible(tid, t) or cloud.provider(t) != CLAUDE:
        return False
    repo = repo_of(t)
    with store.lock:
        blocked = repo_blocked(repo)
    return bool(next_step(t, cloud.available(CODEX), local_ready(but=tid), repo, blocked))


def _move(tid: str, t: dict[str, Any], to: str, why: str, msg: dict[str, Any] | None, requeue: bool,
          before: dict[str, Any] | None = None, local: bool = False) -> dict[str, Any]:
    """The thread goes to the other cloud (or, with `local`, to the local Claude CLI on this host) with the whole
    hand-over. Under the lock."""
    from . import continuity            # (continuity imports cloud, which this module imports)
    if before is not None:
        for k in ("done", "left"):
            if before.get(k):
                t[k] = before[k]
            else:
                t.pop(k, None)
    frm = cloud.provider(t)
    branch = continuity._cloud_branch(tid, t)
    continuity.keep_named(t)
    for k in cloud.KEYS:
        t.pop(k, None)                   # the other cloud's session is new: its first run gets cloud.handover too
    if local:
        t.pop("cloudProvider", None)     # a local thread: the cloud keys are gone above, its engine is Claude's CLI
    else:
        t.update(cloud=True, cloudProvider=to)
    t.pop(continuity.SIDS.get(to, ""), None)
    t["engine"], t["model"], t["run"] = to, continuity._cloud_default_model(tid, t, to), "idle"
    t["handoverNote"] = continuity.handover_note(tid, t, frm, to, why, "", branch, from_cloud=True, to_cloud=not local)
    rec = {"from": frm, "to": LOCAL if local else to, "why": why, "at": store.now(), **({"msg": msg.get("id")} if msg else {}),
           **({"branch": branch} if branch else {})}
    t["overflows"] = [*(t.get("overflows") or [])[-9:], rec]
    t.pop("slotWait", None)
    t.pop("failStreak", None)            # a fresh start on the other cloud: no failures in a row carried over
    if msg is not None and requeue:
        from . import retries
        retries.record(t, "failover", "cloud-overflow", retries.count(t, "failover") + 1, store.now())
        store.preserve_finished(msg, carry_authority=True)
        refused = next((m for m in store.state["messages"] if m.get("id") == msg.get("supersedes")), None)
        if refused is not None:
            refused["launchRefused"] = frm       # a refusal, not the thread's last report (cloud.handover skips it)
        for key in ("limit", "account", "answer", "answeredAt", "cost", "live", "brokeOff", "incomplete"):
            msg.pop(key, None)
        msg.update(state="queued", now=True, overflowFrom=frm)
        t["needs"] = ""
    t["now"] = f"moved to {'local claude' if local else to + ' cloud'}: {why}"
    store.log_decision({"thread": tid, "decision": "cloud-overflow", "from": frm, "to": LOCAL if local else to, "source": "rule",
                        **({"branch": branch} if branch else {}), "reason": f"{frm} cloud: {why}; it goes on " + ("as a local claude run" if local else f"on {to} cloud"),
                        **({"inputs": {"run": msg.get("id")}} if msg else {})})
    return rec


def before_start(tid: str, msg: dict[str, Any]) -> bool:
    """A Claude cloud thread about to make a new session while the board counts `at` Claude cloud runs going starts
    on Codex cloud instead. True when it moved (the start goes on, on Codex). Takes the lock itself."""
    with store.lock:
        t = store.state["threads"].get(tid)
        if (not t or msg.get("review") or not eligible(tid, t) or cloud.provider(t) != CLAUDE or cloud.session(t)
                or running(CLAUDE, but=tid) < at()):
            return False
        snap = dict(t)
    own = repo_of(snap)                                            # (git and the CLI check: outside the lock)
    ready = cloud.available(CODEX)
    local_ok = local_ready(but=tid)
    with store.lock:
        t = store.state["threads"].get(tid)
        if not t or not eligible(tid, t) or cloud.provider(t) != CLAUDE or cloud.session(t):
            return False
        step = next_step(t, ready, local_ok, own, repo_blocked(own))
        n = running(CLAUDE, but=tid)
        if not step or n < at():
            return False
        _move(tid, t, CLAUDE if step == LOCAL else CODEX, f"Claude's cloud is full ({n} tasks running)", msg,
              requeue=False, local=step == LOCAL)
    return True


def overflowed_to_codex(t: dict[str, Any]) -> bool:
    return bool(t.get("cloud")) and cloud.provider(t) == CODEX and (t.get("overflows") or [{}])[-1].get("to") == CODEX


def retire_failed_launch(tid: str, t: dict[str, Any], final: str | None) -> bool:
    """A thread that overflowed to Codex cloud and whose launch failed before any Codex session existed: its request
    guard proves nothing reached Codex (no session, no turn, no client message), so it is retired and the run reads as
    a failed launch, not as a remote turn that may still be going. Outside the lock (board.db)."""
    from . import cloudturns
    if not overflowed_to_codex(t) or t.get("cloudSid") or not str(final or "").startswith("the run ended with an error:"):
        return False
    rec = cloudturns.get_guard(tid)
    if (not isinstance(rec, dict) or rec.get("thread") != tid or not rec.get("run") or rec.get("run") != t.get("runId")
            or rec.get("session") or rec.get("turn") or rec.get("client_message")):
        return False
    return cloudturns.release_guard(tid, str(rec["run"]), state="released", reason="codex-launch-failed",
                                    expected_run=str(rec["run"]))


def after_run(tid: str, t: dict[str, Any], msg: dict[str, Any], final: str | None, errored: bool, repo: str = "",
              available_cloud: frozenset[str] | set[str] | None = None, before: dict[str, Any] | None = None,
              local_ok: bool = False) -> bool:
    """A cloud run that ended because its cloud refused the launch (Claude busy, Codex unreachable or out): the thread
    and the same message go to the other cloud (True). Under the lock; `repo` (repo_of) and `available_cloud` are read
    outside it. `before`: the thread as it was before the refused run was read; where it stood (done, left) is kept
    from there, since the refusal is no report of the work."""
    if not errored or not eligible(tid, t) or msg.get("review") or msg.get("state") == "stopped" or msg.get("stalled"):
        return False
    frm = cloud.provider(t)
    to = OTHER[frm]
    ready = (to in available_cloud) if available_cloud is not None else cloud.available(to)
    text = " ".join(str(final or "").split())
    if frm == CLAUDE:
        if not busy_refusal(t, text):
            return False
        step = next_step(t, ready, local_ok, repo, repo_blocked(repo))
        if not step:
            return False
        _move(tid, t, CLAUDE if step == LOCAL else CODEX, "Claude's cloud refused it: too many tasks at once", msg,
              requeue=True, before=before, local=step == LOCAL)
        return True
    if not ready:
        return False
    if not overflowed_to_codex(t):
        return False                     # a thread that is on Codex cloud by itself: the user's continuity order decides
    out = msg.get("account") in CODEX_OUT or bool(msg.get("limit"))
    launch = not t.get("cloudSid")                                  # no Codex cloud session ever started for it
    if not (out or launch):
        return False
    if launch and not out and repo:
        _blocked()[repo] = _stamp(time.time() + HOLD_SECS)          # other threads of it don't overflow there either
    why = ("Codex is out" if out else "Codex cloud could not launch it") + (f": {text[:160]}" if text else "")
    _move(tid, t, CLAUDE, why, msg, requeue=True, before=before)
    # back on Claude it waits for room there as before: no overflow again for a while (never ping-pongs)
    t["overflowHold"] = _stamp(time.time() + HOLD_SECS)
    return True
