"""Calling the decision engine: one read-only Codex or Claude run, with retries and the Claude fallback."""
import json
import os
import re
import subprocess
import time
from typing import Any
from collections.abc import Callable
from . import agents, brakes, config, continuity, limits, store, textrules, usage
from .shapes import Message, Decision

# The decider on Claude runs in -p mode: anything not allowed here is refused. No shell at all: even an exact
# `git status` runs the repository's core.fsmonitor program. Its git facts come from git_facts() in the prompt.
ENGINE_READ_TOOLS = ["Read", "Grep", "Glob"]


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
    """One read-only Codex (or Claude) run. Returns (final text, info). Tests replace ENGINE with a fake."""
    if agents.agents_engine() == "claude":
        return run_engine_claude(prompt, cwd)
    return run_engine_codex(prompt, cwd)


def effort() -> str:
    """The decider's effort (the Settings page, board-settings.json "effort"."decider"): low unless changed."""
    return config.per_kind("effort", "decider", "low")


def model_claude() -> str:
    """The decider's model on Claude (the Settings page, "models"."decider"): Sonnet unless changed."""
    return agents.claude_spelled(config.per_kind("models", "decider", "")) or "claude-sonnet-5-5"


def pi_thinking(e: str) -> str:
    """An effort as pi --thinking takes it (off, minimal, low, medium, high, xhigh)."""
    e = str(e or "").strip().lower()
    return {"max": "xhigh", "ultra": "xhigh", "none": "off"}.get(e, e) if e else "low"


def run_engine_codex(prompt: str, cwd: str) -> tuple[str, dict[str, Any]]:
    """The decider on Codex: read-only sandbox, low effort."""
    model = config.codex_model()
    args = [agents.find_codex(), "exec", "--json", *(["-m", model] if model else []), "-c", f"model_reasoning_effort={agents.codex_effort(effort())}", "-c", "service_tier=ultrafast",
            "--skip-git-repo-check", "-s", "read-only", "-C", cwd, prompt]
    facts: dict[str, Any] = dict(usage.facts_of(args))
    env = dict(os.environ)
    for k in ("CLAUDE_CODE_CHILD_SESSION", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):
        env.pop(k, None)
    final, info, t0 = "", {}, time.time()
    spent = usage.TokenCount(fresh=True)                 # what the call used (usage.record_call_use, below)
    try:
        if config.refused_exe(args[0]):
            raise RuntimeError(config.refused_exe(args[0]))
        r = subprocess.run(args, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=900, env=env, stdin=subprocess.DEVNULL)
        for line in r.stdout.splitlines():
            try:
                ev = json.loads(line)
            except Exception:
                continue
            it = ev.get("item") or {}
            if ev.get("type") == "item.completed" and it.get("type") == "agent_message" and it.get("text"):
                final = it["text"]
            if ev.get("type") == "turn.completed" and isinstance(ev.get("usage"), dict):
                info["usage"] = ev["usage"]
                spent.see(ev)
            if ev.get("type") == "result" and ev.get("total_cost_usd") is not None:
                info["cost_usd"] = ev["total_cost_usd"]
            if ev.get("type") == "thread.started" and ev.get("thread_id"):
                # what Codex's session file says the call ran with (the run is over: its file is complete)
                facts["reported"] = usage.codex_reported(str(ev["thread_id"]))
        if not final:
            # no reply: say why if Codex did (the account's usage limit, or its exit code)
            tail = (r.stdout or "")[-8000:] + "\n" + (r.stderr or "")[-8000:]
            limit = textrules.usage_limit_at(tail)
            if limit or re.search(r"(?i)usage limit", tail):
                info["usage_limit"], info["error"] = limit or "unknown time", "usage limit"
            elif r.returncode:
                info["error"] = f"codex exited with code {r.returncode}"
    except Exception as e:
        info["error"] = type(e).__name__
    usage.record_call("decider", facts, cwd)
    usage.record_call_use("decider", facts, spent)
    info["secs"] = round(time.time() - t0, 1)
    return final, info


def run_engine_claude(prompt: str, cwd: str) -> tuple[str, dict[str, Any]]:
    """The decider on Claude: read-only tools, no saved session, no MCP servers."""
    # low effort, like the decider on Codex and Pi: given, so the call's record says it (Claude never reports it)
    args = [config.CLAUDE, "-p", "--settings", agents.claude_settings(hook=False), "--model", model_claude(),
            "--effort", agents.claude_effort(effort()), "--output-format", "json",
            "--no-session-persistence", "--strict-mcp-config", "--permission-mode", "default",
            "--allowedTools", ",".join(ENGINE_READ_TOOLS), "--disallowedTools", "Edit,MultiEdit,Write,NotebookEdit,SendMessage,ListAgents"]
    usage.record_call("decider", usage.facts_of(args), cwd)
    env = dict(os.environ)
    for k in ("CLAUDE_CODE_CHILD_SESSION", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):
        env.pop(k, None)
    final, info, t0 = "", {}, time.time()
    try:
        if config.refused_exe(args[0]):
            raise RuntimeError(config.refused_exe(args[0]))
        r = subprocess.run(args, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=900, env=env, input=prompt)       # the prompt on stdin, never in the arguments
        try:
            out = json.loads((r.stdout or "").strip().splitlines()[-1])
        except Exception:
            out = {}
        spent = usage.TokenCount(fresh=True)
        spent.see(out if isinstance(out, dict) else {})
        usage.record_call_use("decider", usage.facts_of(args), spent)
        if not out.get("is_error"):
            final = (out.get("result") or "").strip()
        if out.get("total_cost_usd") is not None:
            info["cost_usd"] = out["total_cost_usd"]
        # the account's usage limit comes as the reply itself ("You've hit your 5-hour limit · resets 4:30am"): it is
        # no decision. Its reset time is kept, the thread waits for it (limits.py)
        at_limit = limits.notice(str(out.get("result") or "")) or limits.notice((r.stderr or "").strip()[-300:]) \
            or (limits.notice((r.stdout or "").strip()[-300:]) if not out else "")
        if at_limit:
            final = ""
        if not final:
            tail = (r.stdout or "")[-8000:] + "\n" + (r.stderr or "")[-8000:]
            if at_limit or re.search(r"(?i)usage limit|limit reached|rate limit", tail):
                info["usage_limit"], info["error"] = at_limit or "unknown time", "usage limit"
            else:
                info["error"] = f"claude exited with code {r.returncode}" if r.returncode else "claude gave no answer"
    except Exception as e:
        info["error"] = type(e).__name__
    info["secs"] = round(time.time() - t0, 1)
    return final, info


PI_READ_TOOLS = "read,grep,find,ls"     # no shell, no edits: Pi answers the decision like the others, read-only


def pi_reply(stdout: str) -> tuple[str, dict[str, Any]]:
    """(final text, info) from `pi -p --mode json` output: the last assistant message's text, the run's cost, and a
    model error (stopReason "error") as the error, read as an account notice when it is one."""
    final, cost = "", 0.0
    info: dict[str, Any] = {}
    for line in (stdout or "").splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        m = ev.get("message") if isinstance(ev, dict) and ev.get("type") == "message_end" else None
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        c = ((m.get("usage") or {}).get("cost") or {}).get("total")
        if isinstance(c, (int, float)):
            cost += float(c)
        if m.get("stopReason") == "error":
            final, info["error"] = "", str(m.get("errorMessage") or "pi model error")[:300]
            continue
        text = "".join(p.get("text") or "" for p in m.get("content") or [] if isinstance(p, dict) and p.get("type") == "text")
        if text.strip():
            final = text.strip()
    if cost:
        info["cost_usd"] = round(cost, 8)
    sig = continuity.classify("pi", info.get("error")) if info.get("error") else {}
    if sig.get("kind") in ("limit", "quota"):
        info["usage_limit"], info["error"] = sig.get("when") or "unknown time", "usage limit"
    elif sig:
        info["account"] = sig["kind"]
    return final, info


def run_engine_pi(prompt: str, cwd: str) -> tuple[str, dict[str, Any]]:
    """The decider on Pi (DeepSeek through OpenRouter by default): one print-mode run, no saved session, read-only
    tools, no extensions or skills from the folder. The prompt goes on stdin, never in the arguments."""
    cmd = config.pi_command()
    info: dict[str, Any] = {}
    t0 = time.time()
    if not cmd:
        return "", {"error": "pi was not found", "secs": 0.0}
    args = [*cmd, "-p", "--mode", "json", "--no-session", "--model", config.pi_model(), "--tools", PI_READ_TOOLS,
            "--no-extensions", "--no-skills", "--thinking", pi_thinking(effort())]
    usage.record_call("decider", usage.facts_of(args), cwd)
    env = dict(os.environ)
    for k in ("CLAUDE_CODE_CHILD_SESSION", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"):
        env.pop(k, None)
    final = ""
    try:
        if config.refused_exe(args[0]):
            raise RuntimeError(config.refused_exe(args[0]))
        r = subprocess.run(args, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=900, env=env, input=prompt)
        final, info = pi_reply(r.stdout)
        spent = usage.TokenCount(fresh=True)
        for line in (r.stdout or "").splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if isinstance(ev, dict):
                spent.see(ev)
        usage.record_call_use("decider", usage.facts_of(args), spent)
        if not final and not info.get("error"):
            info["error"] = f"pi exited with code {r.returncode}" if r.returncode else "pi gave no answer"
    except Exception as e:
        info["error"] = type(e).__name__
    info["secs"] = round(time.time() - t0, 1)
    return final, info


ENGINE = run_engine
# when Codex hits its usage limit, the decision is asked once more on Claude (read-only tools); None turns that off
ENGINE_FALLBACK: Callable[[str, str], tuple[str, dict[str, Any]]] | None = run_engine_claude
# the other engines the decider can fall back to by the user's "decider" order (board-settings.json "continuity")
FALLBACKS: dict[str, Callable[[str, str], tuple[str, dict[str, Any]]]] = {"codex": run_engine_codex, "pi": run_engine_pi}


def engine_failure(text: str, info: dict[str, Any]) -> str:
    """Why one engine call failed ('' when it gave a usable reply). Only the call failing counts: a valid reply the
    board later rejects (no reason, generic text, user-only, ...) is a real decision and is not retried."""
    if info.get("usage_limit"):
        return "usage limit"
    if not (text or "").strip():
        return info.get("error") or "empty reply"
    if not brakes.norm_kind(textrules.parse_decision(text).get("decision")):
        return "no valid DECISION line"
    return ""


def superseded_by_user(tid: str, msg: Message, req_at: str) -> bool:
    """The thread started running, or the user wrote to it (or queued a message), since the engine was asked."""
    with store.lock:
        return tid in store.procs or any(m["thread"] == tid and m["at"] >= req_at and not m.get("by_orch") and m is not msg
                                   and m.get("state") != "deleted" for m in store.state["messages"]) \
            or any(m["thread"] == tid and m["state"] == "queued" for m in store.state["messages"])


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
    why, attempt = "", 0
    for attempt in range(1, len(config.ENGINE_RETRY_WAITS) + 2):
        if attempt > 1 and wait_unless_superseded(tid, msg, req_at, config.ENGINE_RETRY_WAITS[attempt - 2]):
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
            # (the reply as written is kept beside the decision: the log shows it when the board gives it back)
            return textrules.parse_decision(text), dict(info, reply=(text or "").strip()[:1500]), "", attempt
        store.log_decision({"thread": tid, "decision": "engine-retry", "attempt": attempt, "error": why,
                      "usage_limit": info.get("usage_limit", ""), "engine_secs": info.get("secs"),
                      **brakes.cost_fields(info), "inputs": {"run": msg.get("id")}})   # a failed try can cost too
        if why == "usage limit":
            # the engine is out until its limit resets: ask the next ones of the user's "decider" order instead (Claude
            # after Codex when continuity is off), same prompt, read-only tools
            failed = agents.agents_engine()
            when = str(info.get("usage_limit") or "")
            when = "" if when == "unknown time" else when
            with store.lock:
                if continuity.enabled():             # out for every thread's runs too, until it resets
                    continuity.mark_out({"engine": failed, "kind": "limit", "when": when,
                                         "until": limits.until(when) if when else ""}, tid)
                chain = continuity.decider_chain(failed)
            for name in chain:
                runner = ENGINE_FALLBACK if name == "claude" else FALLBACKS.get(name)
                if runner is None:
                    continue
                try:
                    text2, info2 = runner(prompt, cwd)
                except Exception as e:
                    text2, info2 = "", {"error": f"{type(e).__name__}: {textrules.short(str(e), 120)}"}
                info2 = dict(info2 or {}, fallback_from=f"{failed} usage limit")
                why2 = engine_failure(text2, info2)
                store.log_decision({"thread": tid, "decision": "engine-fallback", "engine": name, "ok": not why2,
                              "error": why2, "engine_secs": info2.get("secs"), **brakes.cost_fields(info2),
                              "inputs": {"run": msg.get("id")}})
                if not why2:
                    # its cost is in this entry: the decision entry doesn't add it again
                    info2 = dict(info2, cost_logged=True, reply=(text2 or "").strip()[:1500])
                    return textrules.parse_decision(text2), info2, "", attempt + 1
                info = dict(info, fallback_error=why2)
            break
    return textrules.parse_decision(""), info, why, attempt
