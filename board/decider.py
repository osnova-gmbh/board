"""Calling the decision engine: one read-only Codex or Claude run, with retries and the Claude fallback."""
import contextlib
import contextvars
import os
import time
import subprocess
from typing import Any
from collections.abc import Callable
from . import retries
from . import agents, brakes, continuity, engines, limits, store, textrules
from .core import config
from .engines import antigravity, claude, codex, fixture_agent, oneshot, pi
from .shapes import Message, Decision

# The decider on Claude runs in -p mode: anything not allowed here is refused. No shell at all: even an exact
# `git status` runs the repository's core.fsmonitor program. Its git facts come from git_facts() in the prompt.
ENGINE_READ_TOOLS = oneshot.ENGINE_READ_TOOLS


def git_facts(cwd: str) -> str:
    """The branch and the last commits of the thread's folder, for the engine's prompt, read by the board with every
    program-running option off. Only commands that read stored commits: `git status` and `git diff` look at the working
    files and can run the repository's clean filters (from .gitattributes), which no -c option can switch off by name.
    '' when it isn't a repository."""
    env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    out: list[str] = []
    for args in (["rev-parse", "--abbrev-ref", "HEAD"],
                 ["log", "--oneline", "--no-decorate", "--no-show-signature", "--no-textconv", "-8"]):
        try:
            r = subprocess.run(["git", "-C", cwd, *config.GIT_SAFE, *args], capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=20, stdin=subprocess.DEVNULL, env=env)
        except Exception:
            return ""
        if r.returncode:
            return "" if not out else "\n".join(out)
        out.append(f"$ git {args[0]}\n{(r.stdout or '').strip()[:1500] or '(nothing)'}")
    return "\n".join(out)


def run_engine(prompt: str, cwd: str) -> tuple[str, dict[str, Any]]:
    """One read-only Codex, Claude, Antigravity, or fixture-agent run. Returns (final text, info). Tests replace ENGINE with a fake."""
    if os.environ.get("BOARD_DECIDER_MODE", "").strip().lower() in ("fixture", "stub") and agents.fixture_enabled():
        return run_engine_fixture(prompt, cwd)
    engine = agents.own_engine("decider")
    if engine == engines.FIXTURE:
        return run_engine_fixture(prompt, cwd)
    if limited := known_limit():
        return "", limited
    if engine == engines.CLAUDE:
        return run_engine_claude(prompt, cwd)
    if engine == engines.ANTIGRAVITY:
        return run_engine_antigravity(prompt, cwd)
    return run_engine_codex(prompt, cwd)


def known_limit() -> dict[str, Any]:
    """Do not spend a command's approval timeout on an account already known to be at its limit."""
    engine = agents.own_engine("decider")
    with store.lock:
        out = (store.state.get("accounts") or {}).get(continuity.account(engine)) or {}
        if continuity.enabled() and out.get("kind") == "limit" and continuity.is_out(engine):
            return {"usage_limit": out.get("when") or "unknown time", "error": "usage limit", "skipped": True}
    return {}


def effort() -> str:
    """The decider's effort (the Settings page, board-settings.json "effort"."decider"): low unless changed."""
    return config.per_kind("effort", "decider", "low")


def model_claude() -> str:
    """The decider's model on Claude (the Settings page, "models"."decider"): Sonnet unless changed."""
    return agents.claude_spelled(config.per_kind("models", "decider", "")) or "claude-sonnet-5-5"


pi_thinking = oneshot.thinking
pi_reply = oneshot.reply


def run_engine_codex(prompt: str, cwd: str) -> tuple[str, dict[str, Any]]:
    """The decider on Codex: read-only sandbox, low effort (board/engines/codex.py)."""
    return codex.ENGINE.ask(prompt, cwd, effort=effort())


# set while a step check (board/steps.py) asks the engine: on Claude it then gets no tools and no prompt cache
_step = contextvars.ContextVar("decider_step", default=False)


@contextlib.contextmanager
def step_check():
    """The engine calls made inside are step checks (one command or tool call to allow or refuse), not decisions."""
    token = _step.set(True)
    try:
        yield
    finally:
        _step.reset(token)


def run_engine_claude(prompt: str, cwd: str) -> tuple[str, dict[str, Any]]:
    """The decider on Claude: read-only tools (none for a step check), no saved session, no MCP servers, the board's
    short system prompt and the 5-minute cache (board/engines/claude.py)."""
    return claude.ENGINE.ask(prompt, cwd, effort=effort(), model=model_claude(), step=_step.get())


def run_engine_pi(prompt: str, cwd: str) -> tuple[str, dict[str, Any]]:
    """The decider on Pi (DeepSeek through OpenRouter by default): one print-mode run, read-only tools (board/engines/pi.py)."""
    return pi.ENGINE.ask(prompt, cwd, effort=effort())


def run_engine_antigravity(prompt: str, cwd: str) -> tuple[str, dict[str, Any]]:
    """The decider on Antigravity in plan mode without tool permissions (board/engines/antigravity.py)."""
    return antigravity.ENGINE.ask(prompt, cwd, summary_thread="decider")


def run_engine_fixture(prompt: str, cwd: str) -> tuple[str, dict[str, Any]]:
    """Deterministic zero-cost decider on fixture-agent (subprocess or stub mode, board/engines/fixture_agent.py)."""
    return fixture_agent.ENGINE.ask(prompt, cwd, effort=effort())


ENGINE = run_engine
# when Codex hits its usage limit, the decision is asked once more on Claude (read-only tools); None turns that off
ENGINE_FALLBACK: Callable[[str, str], tuple[str, dict[str, Any]]] | None = run_engine_claude
# the other engines the decider can fall back to by the user's "decider" order (board-settings.json "continuity")
FALLBACKS: dict[str, Callable[[str, str], tuple[str, dict[str, Any]]]] = {
    engines.CODEX: run_engine_codex,
    engines.ANTIGRAVITY: run_engine_antigravity,
    engines.PI: run_engine_pi,
    engines.FIXTURE: run_engine_fixture,
}


def engine_failure(text: str, info: dict[str, Any]) -> str:
    """Why one engine call failed ('' when it gave a usable reply). Only the call failing counts: a valid reply the
    board later rejects (no reason, generic text, user-only, ...) is a real decision and is not retried."""
    if info.get("usage_limit"):
        return "usage limit"
    if not (text or "").strip():
        return info.get("error") or "empty reply"
    d = textrules.parse_decision(text)
    kind = brakes.norm_kind(d.get("decision"))
    if not kind:
        return "no valid DECISION line"
    # Missing reasons have their own one-shot correction in decide_next.
    required = {"continue": "message", "ask-user": "ask_user", "pause": "ask_user", "review": "review",
                "park": "waits_for", "spawn": "spawn"}.get(kind)
    if required and not d.get(required) and not (kind == "park" and d.get("wait_on")):
        return f"missing {required.upper().replace('_', ' ')} for {kind}"
    if kind == "spawn" and not all(d["spawn"].values()):
        return "incomplete SPAWN"
    if kind == "review" and len(d["review"].split()) != 1:
        return "expected one REVIEW"
    return ""


def fallback_after_limit(tid: str, prompt: str, cwd: str, info: dict[str, Any], inputs: dict[str, Any],
                         failure: Callable[[str, dict[str, Any]], str] = engine_failure) -> tuple[str, dict[str, Any]]:
    """The same read-only failover for course and command decisions. A valid no is never retried.
    Each caller validates its own reply protocol; a STEP reply must not be checked for a DECISION line."""
    failed = agents.own_engine("decider")
    when = str(info.get("usage_limit") or "")
    when = "" if when == "unknown time" else when
    with store.lock:
        if continuity.enabled() and not info.get("skipped"):
            # a limit that names no reset is out for the user's wait_minutes, not "ask it again next time"
            continuity.mark_out({"engine": failed, "kind": "limit", "when": when,
                                 "until": limits.until(when, engine=failed) if when else continuity.unknown_until()}, tid)
        chain = continuity.decider_chain(failed)
    for name in chain:
        runner = ENGINE_FALLBACK if name == "claude" else FALLBACKS.get(name)
        if runner is None:
            continue
        with store.lock:
            thread = store.state["threads"].get(tid, {})
            retries.record(thread, "fallback", "decision-limit", retries.count(thread, "fallback") + 1, store.now())
        try:
            text2, info2 = runner(prompt, cwd)
        except Exception as e:
            text2, info2 = "", {"error": f"{type(e).__name__}: {textrules.short(str(e), 120)}"}
        info2 = dict(info2 or {}, fallback_from=f"{failed} usage limit")
        why2 = failure(text2, info2)
        store.log_decision({"thread": tid, "decision": "engine-fallback", "engine": name, "ok": not why2,
                            "error": why2, "engine_secs": info2.get("secs"), **brakes.cost_fields(info2), "inputs": inputs})
        if not why2:
            with store.lock:
                retries.reset(thread, "fallback")
            return text2, dict(info2, cost_logged=True, reply=(text2 or "").strip()[:1500])
        info = dict(info, fallback_error=why2)
    return "", info


def superseded_by_user(tid: str, msg: Message, req_at: str) -> bool:
    """The thread started running, or the user wrote to it (or queued a message), since the engine was asked."""
    with store.lock:
        # Append order survives persistence and distinguishes turns stamped in the same second.
        mine = [m for m in store.state["messages"] if m["thread"] == tid and m.get("state") != "deleted"]
        if tid in store.procs or any(m.get("state") == "queued" and not m.get("review") for m in mine):
            return True
        for index, m in enumerate(mine):
            if m is msg or (msg.get("id") and msg["id"] == m.get("id")):
                return any(not later.get("review") for later in mine[index + 1:])
        return any(m["at"] >= req_at and m.get("principal") == "user" and not m.get("review") for m in mine)


def wait_unless_superseded(tid: str, msg: Message, req_at: str, secs: float) -> bool:
    """Wait secs before the next engine attempt; True as soon as the user or a run takes over the thread."""
    waited = 0.0
    while True:
        if superseded_by_user(tid, msg, req_at):
            return True
        if waited >= secs:
            return False
        step = min(5.0, secs - waited)
        config.SLEEP(step)
        waited += step


def ask_engine(tid: str, msg: Message, prompt: str, cwd: str, req_at: str) -> tuple[Decision, dict[str, Any], str, int]:
    """Ask the engine for one decision, retrying after ENGINE_RETRY_WAITS when the call itself fails.
    Returns (decision, info, failure, attempts): failure is '' on success, 'superseded' when the user or a run took
    over during a wait, else the last error. The usage limit is not retried: asking again can't help until it resets."""
    info: dict[str, Any] = {}
    why, attempt, delay = "", 0, 0.0
    with store.lock:
        thread = store.state["threads"].get(tid, {})
        pending = thread.get("retry", {})
        if pending.get("scope") == "decision" and pending.get("message") == msg.get("id"):
            attempt = retries.count(thread, "decision")
            delay = max(0.0, store.ts(pending.get("nextTry")) - time.time())
        else:
            retries.reset(thread, "decision")
    while True:
        attempt += 1
        if attempt > 1 and wait_unless_superseded(tid, msg, req_at, delay):
            with store.lock:
                retries.reset(thread, "decision")
            return textrules.parse_decision(""), info, "superseded", attempt - 1
        try:
            text, info = ENGINE(prompt, cwd)
        except Exception as e:
            import traceback
            with open(config.LOGS / "engine-errors.log", "a", encoding="utf-8") as f:
                f.write(f"{store.now()} {tid} run {msg.get('id')} engine attempt {attempt}\n{traceback.format_exc()}\n")
            text, info = "", {"error": f"{type(e).__name__}: {textrules.short(str(e), 120)}"}
        info = info or {}
        why = engine_failure(text, info)
        if not why:
            with store.lock:
                retries.reset(thread, "decision")
            # (the reply as written is kept beside the decision: the log shows it when the board gives it back)
            return textrules.parse_decision(text), dict(info, reply=(text or "").strip()[:1500]), "", attempt
        if why == "usage limit":
            with store.lock:
                retries.reset(thread, "decision")
        if why == "usage limit" and info.get("skipped"):
            # the engine was not called (known_limit: its account is out until its reset): no try to log, the user's
            # decider order goes on at once. 19 Dec: ~70 engine-retry lines an hour for an engine out for 4 days
            text2, info = fallback_after_limit(tid, prompt, cwd, info, {"run": msg.get("id")})
            if text2:
                return textrules.parse_decision(text2), info, "", attempt
            break
        store.log_decision({"thread": tid, "decision": "engine-retry", "attempt": attempt, "error": why,
                      "usage_limit": info.get("usage_limit", ""), "engine_secs": info.get("secs"),
                      **brakes.cost_fields(info), "inputs": {"run": msg.get("id")}})   # a failed try can cost too
        if why == "usage limit":
            text2, info = fallback_after_limit(tid, prompt, cwd, info, {"run": msg.get("id")})
            if text2:
                return textrules.parse_decision(text2), info, "", attempt + 1
            break
        with store.lock:
            n = retries.count(thread, "decision")
            if n >= len(config.ENGINE_RETRY_WAITS) or n != attempt - 1:
                break
            delay = config.ENGINE_RETRY_WAITS[n]
            r = retries.record(thread, "decision", "decision-engine", n + 1, limits._stamp(time.time() + delay))
            r["message"] = msg.get("id")
        store.save_and_push()
    return textrules.parse_decision(""), info, why, attempt
