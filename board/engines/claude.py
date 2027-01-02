"""Claude Code (`claude -p`), the board's default engine. A thread's run is driven by steer_runner.py (stream-json in and
out, so a message sent while it works goes into the same conversation); a probe is a plain run that answers once."""
import json
import re
import time
import subprocess
import pathlib
import shutil
import sys
from typing import Any

from .. import agents, capabilities, compaction, config, grants, permissions, policy, store
from .base import RunContext, RunPlan
from .caps import CAPS
from .host import AskResult, Completed, Host, Invocation, SessionSpec
from . import limits as recognise
from .oneshot import ENGINE_READ_TOOLS
from . import wording
from .wording import SIGNATURES as _WORDING

SIGNATURES = _WORDING["claude"]               # what an account that stops Claude says (engines/wording.py)
MESSAGE_MARK = "\n\nThe user's message:\n"


ULTRACODE_FROM = (2, 1, 203)          # first Claude Code that takes --effort ultracode (its model-config documentation)
HOOK_ON_FAILURE_FROM = (2, 1, 295)     # first Claude Code with "onFailure" on command hooks (its hooks documentation)
VERSION_TTL = 3600                      # seconds a version read stands: a CLI upgraded while the board runs is seen within the hour
_version: dict[str, tuple[float, tuple[int, ...] | None]] = {}

# The decision engine's own system prompts, in place of Claude Code's. Only how to answer: the message itself says what
# the engine is and holds everything a decision rests on (the thread, its answer, the rules, the reply format). A role
# written here moves the answers (a "you check whether it may go ahead" line turned allowed steps into refusals, 20 Dec).
ANSWER_ONLY = "Answer only in the format the message asks for, with nothing before or after it."
# Three safety rules (W2.6), soft rules in words, no role: never send work into a customer system (T1853), never route
# around a refusal (T1880), state only facts the message or the folder holds. Short on purpose: it is sent with every decision.
DECIDER_RULES = ("Never send work into a customer system. Never route around a refusal: if something was refused, "
                 "do not find another way to the same end. State only facts that are in the message or the folder. ")
DECIDER_SYSTEM = ("You may read files in the working folder with Read, Grep and Glob; you cannot change anything. "
                  + DECIDER_RULES + ANSWER_ONLY)
STEP_SYSTEM = ANSWER_ONLY


def decider_env(step: bool) -> dict[str, str]:
    """The decision engine's prompt cache and context, set through the CLI's environment (read from Claude Code
    2.1.353's own settings): a decision is written once and read at most by its own next turns, so the 5-minute cache
    (1.25x input) instead of the one-hour one (2x) a subscription gets by default; a step check is one turn whose prompt
    is never read again, so no cache at all. CLAUDE.md files are left out: the board's prompt says what applies."""
    env = {"CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1"}
    if step:
        env["DISABLE_PROMPT_CACHING"] = "1"
    else:
        env.update(CLAUDE_CODE_PROMPT_CACHE_TTL="5m", FORCE_PROMPT_CACHING_5M="1")   # the second for older CLIs
    return env


class Claude:
    caps = CAPS["claude"]

    def missing(self) -> str:
        """Why Claude can't run on this PC ('' when it can): its program isn't found, or is one the board won't start."""
        exe = config.CLAUDE
        if not (pathlib.Path(exe).is_file() or shutil.which(exe)):
            return "claude was not found on this PC: set BOARD_CLAUDE to the claude program"
        return config.refused_exe(exe)

    def transcript(self, sid: str | None) -> str:
        return agents.claude_transcript(sid)

    def handover(self, thread: dict[str, Any], tid: str = "") -> str:
        """First Claude run of a thread a Codex, Pi or Antigravity agent worked on."""
        return agents.takeover(tid, thread, "claude")

    def plan_run(self, ctx: RunContext) -> RunPlan:
        """The run for this message: the thread's conversation resumed (ccid), the board's settings, hook and bridge.
        A probe answers once (its message goes on stdin, messages sent meanwhile wait for it); every other run is
        steerable. plan.planned: an "Opus plans, Sonnet executes" thread's planning run (marked planned once it started)."""
        tid, t, run_id, text = ctx.tid, ctx.thread, ctx.run_id, ctx.text
        if not t.get("ccid") and (t.get("codex_sid") or t.get("pi_sid") or t.get("agy_sid")):
            # a Codex, Pi or Antigravity thread moved to Claude: the first Claude run gets where it stands and the earlier history
            text = self.handover(t, tid) + MESSAGE_MARK + text
        argv = agents.claude_args(tid, t, text, run_id)
        compact_env = compaction.claude_env(t)
        if t.get("kind") == "probe":
            return RunPlan(argv, prompt=text, env=compact_env)
        # steerable: steer_runner.py keeps Claude's stdin open (stream-json input), so a message sent while it
        # works goes into the same conversation instead of stopping the run (board/steer.py)
        rdir = ctx.run_dir()
        (rdir / "steer").mkdir(parents=True, exist_ok=True)
        cfg: dict[str, Any] = {"engine": "claude", "argv": argv, "cwd": t["cwd"], "text": text,
                               "steer_dir": str(rdir / "steer"), "stop_file": str(rdir / "stop")}
        switch = agents.plan_switch(tid, t)       # Opus plans, Sonnet executes: the model from its first file edit
        if switch:
            cfg["switch_model"] = {"to": switch, "at": list(agents.CLAUDE_EDIT_TOOLS),
                                   "shell": list(agents.CLAUDE_SHELL_TOOLS), "writes": agents.SHELL_WRITES,
                                   "writes_raw": agents.SHELL_WRITES_RAW}
        (rdir / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        return RunPlan(ctx.runner_args(self.caps.runner, rdir / "run.json"),
                       env=compact_env, runner_engine="claude", steer_dir=cfg["steer_dir"], stop_file=cfg["stop_file"], planned=bool(switch))

    def ask(self, prompt: str, cwd: str, *, effort: str = "low", model: str = "",
            summary_thread: str | None = None, step: bool = False) -> tuple[str, dict[str, Any]]:
        """One read-only call (the decision engine's): read-only tools, no saved session, no MCP servers. Returns (final
        text, info): info has secs, cost_usd, and usage_limit and error when it failed. A model the account refuses is
        asked for once: the same call goes to the one before it (config.claude_in).
        step: a step check (one command or tool call to allow or refuse): no tools at all, one turn, no prompt cache."""
        from .. import compaction, continuity, limits, usage      # (here: these import the board's runs, which import the drivers)
        # low effort, like the decider on Codex and Pi: given, so the call's record says it (Claude never reports it)
        if summary_thread is not None:
            model = agents.claude_spelled(config.per_kind("models", "summary", "")) or "claude-haiku-5-5"
        model = config.claude_in(model)
        if summary_thread is not None:
            args = self.summary_args(model, config.per_kind("effort", "summary", "low"))
        else:
            args = self.decider_args(model, effort, step=step)
        kind = "summary" if summary_thread is not None else "decider"
        facts = usage.facts_of(args)
        call_id = usage.record_call(kind, facts, cwd, summary_thread or "")
        env = config.clean_env(strip_session=True)
        if not compaction.settings().enabled:
            env.pop("CLAUDE_CODE_AUTO_COMPACT_WINDOW", None)      # mode off means unset, as in runs.agent_env
        if summary_thread is None:
            env.update(decider_env(step))
        final, info, t0 = "", {}, time.time()
        recorded_use = refused = False
        try:
            if config.refused_exe(args[0]):
                raise RuntimeError(config.refused_exe(args[0]))
            r = subprocess.run(args, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=180 if summary_thread is not None else 900, env=env, input=prompt)       # the prompt on stdin, never in the arguments
            try:
                out = json.loads((r.stdout or "").strip().splitlines()[-1])
            except Exception:
                out = {}
            spent = usage.TokenCount(fresh=True)          # what the call used, for the run ledger
            spent.see(out if isinstance(out, dict) else {})
            if spent.fields().get("use"):
                usage.record_call_use(kind, facts, spent, summary_thread or "", call_id)
                recorded_use = True
            if not out.get("is_error"):
                final = (out.get("result") or "").strip()
            elif continuity.classify("claude", str(out.get("result") or "")).get("kind") == "model":
                refused = True
                with store.lock:
                    continuity.refuse_claude(model)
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
                if at_limit or wording.SAYS_LIMIT.search(tail):
                    info["usage_limit"], info["error"] = at_limit or "unknown time", "usage limit"
                else:
                    info["error"] = f"claude exited with code {r.returncode}" if r.returncode else "claude gave no answer"
        except Exception as e:
            info["error"] = type(e).__name__
        if not recorded_use:
            outcome = "limit" if info.get("usage_limit") else ("error" if info.get("error") else "empty")
            usage.record_call_end(call_id, kind, facts, outcome=outcome, reason=str(info.get("error") or ""), thread=summary_thread or "")
        if refused and config.claude_in(model) != model:
            return self.ask(prompt, cwd, effort=effort, model=model, summary_thread=summary_thread)
        info["secs"] = round(time.time() - t0, 1)
        return final, info

    def invocation(self, spec: SessionSpec, host: Host) -> Invocation:
        """The standalone one-shot call (host.OneShotDriver): `claude -p` with the decision engine's short system prompt,
        read-only tools (Read, Grep, Glob), no MCP servers, JSON out, the prompt on stdin. The program comes from the
        host, never from the board's settings. A spec with a session_id resumes that conversation; else none is saved."""
        exe = host.which("claude")
        if not exe:
            raise RuntimeError("claude was not found on this PC")
        tools = ",".join(ENGINE_READ_TOOLS)
        argv = [exe, "-p", *(["--model", spec.model] if spec.model else []),
                "--effort", agents.claude_effort(spec.effort), "--output-format", "json",
                *(["--resume", spec.session_id] if spec.session_id else ["--no-session-persistence"]),
                "--strict-mcp-config", "--permission-mode", "default", "--system-prompt", DECIDER_SYSTEM,
                "--tools", tools, "--allowedTools", tools,
                "--disallowedTools", "Edit,MultiEdit,Write,NotebookEdit,SendMessage,ListAgents"]
        return Invocation(argv, spec.cwd, stdin=spec.prompt, env=decider_env(step=False), timeout=spec.timeout)

    def reply(self, spec: SessionSpec, done: Completed) -> AskResult:
        """The reply from `claude -p --output-format json`: its result, its cost, and a usage limit or an account notice
        (a model the account refuses, a sign-in that no longer holds) as the error."""
        try:
            out = json.loads((done.stdout or "").strip().splitlines()[-1])
        except (IndexError, ValueError):
            out = {}
        if not isinstance(out, dict):
            out = {}
        said = str(out.get("result") or "")
        final = "" if out.get("is_error") else said.strip()
        info: dict[str, Any] = {}
        if out.get("total_cost_usd") is not None:
            info["cost_usd"] = out["total_cost_usd"]
        at_limit = recognise.notice(said) or recognise.notice((done.stderr or "").strip()[-300:]) \
            or (recognise.notice((done.stdout or "").strip()[-300:]) if not out else "")
        if at_limit:
            final = ""
        if not final:
            tail = (done.stdout or "")[-8000:] + "\n" + (done.stderr or "")[-8000:]
            sig = recognise.classify("claude", said.strip() or (done.stderr or "").strip())
            if at_limit or wording.SAYS_LIMIT.search(tail) or sig.get("kind") in ("limit", "quota"):
                info["usage_limit"], info["error"] = at_limit or sig.get("when") or "unknown time", "usage limit"
            else:
                if sig:
                    info["account"] = sig["kind"]
                info["error"] = (f"claude exited with code {done.returncode}" if done.returncode
                                 else (said.strip()[:300] or "claude gave no answer"))
        return AskResult(final, info)

    def version(self) -> tuple[int, ...] | None:
        """The installed Claude Code's version as a tuple, or None where it can't be read. Asked again after VERSION_TTL."""
        exe = config.CLAUDE
        if exe not in _version or time.time() - _version[exe][0] > VERSION_TTL:
            try:
                out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=20,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
                m = re.search(r"(\d+)\.(\d+)\.(\d+)", out)
                _version[exe] = (time.time(), tuple(int(x) for x in m.groups()) if m else None)
            except Exception:      # a version that can't be read never stops a run: the field is left out
                _version[exe] = (time.time(), None)
        return _version[exe][1]


    def fast(self, tid: str, t: dict[str, Any]) -> bool:
        """The run gets Claude's fast mode: its brief asked for speed fast and its model has one (CLAUDE_FAST_MODELS);
        on any other model it runs at normal speed and its ledger row says so (args: runNotes)."""
        return agents.thread_speed(t) == "fast" and agents.claude_model(tid, t) in agents.CLAUDE_FAST_MODELS

    def knows_ultracode(self) -> bool:
        """The installed Claude Code takes --effort ultracode; else the run gets xhigh and "ultracode" in --settings."""
        v = self.version()
        return v is not None and v >= ULTRACODE_FROM

    def hook_fails_closed(self) -> bool:
        """The installed Claude Code knows "onFailure" on command hooks. Where it can't be told (no version), the field is
        left out: an older CLI would not block on a failed hook anyway, and today's settings stay as they are."""
        v = self.version()
        return v is not None and v >= HOOK_ON_FAILURE_FROM


    def settings(self, hook: bool = True, cwd: str = "", tid: str = "", run: str = "", go_aheads: list[dict[str, Any]] | None = None,
                 ultracode: bool = False, fast: bool = False) -> str:
        """--settings for every Claude run the board starts: fast mode only when the thread's brief asked for it
        (fast=True, "speed": "fast"), and a question before reading secret files
        (an "ask" rule wins over the CLI's free reads inside the folder and over allowed tools). For runs that have a
        shell (hook=True): the board's command hook, which checks every shell command against the user's policy before
        it runs (policy_hook.py), and what the policy leaves to the agent, told to Claude's own safety check.
        tid, run: the thread and run the hook asks the board about (what a go-ahead in force approves is let through with
        an explicit "allow", so Claude's own safety check does not second-guess it). go_aheads: the go-aheads in force for
        the run (grants.describe), told to that safety check too. ultracode: the thread's brief asked for it ("ultracode":
        true here works on every CLI that knows it; an older one ignores it and runs at the --effort it is given)."""
        own = agents.edit_rules()
        s: dict[str, Any] = {"fastMode": fast, "permissions": {"ask": [*permissions.ASK_RULES, *own["ask"]], "deny": own["deny"]}}
        if ultracode:
            s["ultracode"] = True
        if hook:
            folder, policy_sha = agents.runtime()
            cmd = {"type": "command", "command": sys.executable,
                   "args": [*agents.PY_FLAGS, "-c", agents.LAUNCH, str(folder / agents.HOOK), agents.runtime_sha(agents.HOOK), "--board-home", str(config.HERE), "--board-port", str(config.PORT),
                            "--board-data", str(config.DATA), "--expect", policy_sha,
                            "--expect-ghcalls", agents.runtime_sha("board/ghcalls.py"),
                            *(["--board-thread", tid, "--board-run", run] if tid and run else [])],
                   "timeout": agents.HOOK_TIMEOUT,
                   # a hook that times out or crashes blocks the command instead of letting it through (Claude Code 2.1.295 on)
                   **({"onFailure": "block"} if self.hook_fails_closed() else {})}
            s["hooks"] = {"PreToolUse": [{"matcher": m, "hooks": [cmd]} for m in ("Bash", "PowerShell", "Write", "Edit", "MultiEdit", "NotebookEdit")]}
            env = policy.auto_mode_environment(cwd, go_aheads)
            if env:
                s["autoMode"] = {"environment": ["$defaults", *env]}
        return json.dumps(s)


    def args(self, tid, t, text, run_id, resume=True, fork_from=""):
        """A Claude agent run on the board: its conversation, permission cards through the board, the board's rules.
        The message (text) is NOT in the arguments: the caller gives it on stdin (runs.spawn), so no message can turn into
        options, and no other program sees it in the process list.
        fork_from: the id of a saved conversation to start from as a COPY (--resume <id> --fork-session): the run has its
        whole history, and what it adds never lands in the original (the orchestrator's intake runs, board/intake.py)."""
        with store.lock:
            go_aheads = grants.describe(t)                 # what holds for this run: told to Claude's own safety check
        ultra = agents.thread_ultracode(t)
        args = [config.CLAUDE, "-p", "--settings", self.settings(cwd=str(t.get("cwd") or ""), tid=str(tid), run=str(run_id),
                                                                   go_aheads=go_aheads, ultracode=ultra,
                                                                   fast=self.fast(tid, t))]
        if resume and not fork_from and t.get("ccid") and not agents.claude_transcript(t["ccid"]):
            # its conversation was never saved (older review runs) or is gone: resuming it ends the run at once, every time;
            # the run starts a fresh one instead, and the old id stays on record
            with store.lock:
                t.setdefault("oldCcids", []).append(t["ccid"])
                t["ccid"] = ""
        if fork_from:
            args += ["--resume", fork_from, "--fork-session"]
        elif resume and t.get("ccid"):
            args += ["--resume", t["ccid"]]          # no conversation yet: the first run starts one
        model, effort = agents.claude_model(tid, t), agents.thread_effort(tid, t)
        if ultra and self.knows_ultracode():
            effort = agents.ULTRACODE                # xhigh with ultracode on, and the run's ledger row says so
        notes = [] if self.fast(tid, t) or agents.thread_speed(t) != "fast" else \
            [f"speed fast ran as normal: {model} has no fast mode (Claude Code runs it on {', '.join(agents.CLAUDE_FAST_MODELS)})"]
        with store.lock:                             # what the thread's row shows: what its latest run asks for
            t["runModel"], t["runEffort"], t["runNotes"] = model, effort, notes
        args += ["--model", model, "--effort", effort]
        args += compaction.claude_cli_args(t)
        # a read-only thread (the review capability profile, plan mode, a probe in its parent's folder) runs in plan
        # mode and can't leave it, as Codex runs it read-only and Pi without a shell: blocking the edit tools alone
        # would leave Bash free to change the repository
        read_only = tid != "ORCH" and agents.read_only(t)
        args += ["--output-format", "stream-json", "--verbose",
                 "--permission-mode", "plan" if read_only else agents.thread_mode(t), "--permission-prompts", "host",
                 "--permission-prompt-tool", "mcp__board__approve", "--mcp-config", agents.mcp_config(tid, run_id, t=t),
                 "--append-system-prompt-file", agents.system_file(tid, t, run_id)]
        profiled = capabilities.enforced(tid, t)
        if profiled:
            args.append("--strict-mcp-config")   # only --mcp-config's servers: never the user's ambient ones
        for d in (config.codex_dirs(t) if t.get("codex_sid") else []):
            if pathlib.Path(d).is_dir():
                args += ["--add-dir", d]             # the folders it could reach as a Codex thread
        with store.lock:                                  # the thread's own "always", and the user's for every thread
            mine = [*(t.get("allowed") or []), *grants.everywhere()["tools"]]
        if ultra:
            mine.append("Workflow")                       # ultracode's multi-agent workflows need the tool in -p
        allowed = list(dict.fromkeys(x for x in mine if isinstance(x, str) and x and "," not in x and x not in permissions.SAFE_TOOLS))
        args += ["--allowedTools", ",".join(permissions.SAFE_TOOLS + permissions.allow_patterns() + allowed)]
        no_tools = ["SendMessage", "ListAgents"]                   # board agents talk to the user only through the board
        if profiled:                                               # what the thread's capability profile leaves out
            no_tools += [x for x in capabilities.disallowed_tools_for(capabilities.profile_of(t)) if x not in no_tools]
        if t.get("kind") == "probe":
            args += ["--max-budget-usd", f"{config.PROBE_COST_CAP:.2f}"]    # the probe's cost cap, held by the CLI itself
        if read_only:
            no_tools += ["Edit", "MultiEdit", "Write", "NotebookEdit", "ExitPlanMode"]   # plan mode, and it can't leave it
        args += ["--disallowedTools", ",".join(dict.fromkeys(no_tools))]
        return args

    def review_args(self, model: str, effort: str, system_prompt_file: str) -> list[str]:
        """An independent review: a full Claude agent with a fresh conversation (saved: the orchestrator may ask it more),
        in the reviewed thread's folder. The review text goes on stdin."""
        return [config.CLAUDE, "-p", "--settings", self.settings(), "--output-format", "stream-json", "--verbose",
                "--permission-mode", "auto", "--strict-mcp-config",
                "--append-system-prompt-file", system_prompt_file, "--disallowedTools", "SendMessage,ListAgents,Edit,MultiEdit,Write,NotebookEdit",
                "--model", model, "--effort", agents.claude_effort(effort)]

    def decider_args(self, model: str, effort: str, step: bool = False) -> list[str]:
        """The decision engine's call: the board's short prompt in place of Claude Code's own system prompt (whose tool
        guide, environment and CLAUDE.md made an 18k-token prefix, written to the cache for every decision and never read
        again: 19 Dec, ~$100 a day). A decision may read the thread's folder (Read, Grep, Glob: the only tools whose
        definitions are sent); a step check has everything it needs in its message: no tools, one turn. The prompt goes
        on stdin; the cache settings go in the environment (decider_env)."""
        tools = [] if step else list(ENGINE_READ_TOOLS)
        args = [config.CLAUDE, "-p", "--settings", agents.claude_settings(hook=False), "--model", model,
                "--effort", agents.claude_effort(effort), "--output-format", "json",
                "--no-session-persistence", "--strict-mcp-config", "--permission-mode", "default",
                "--system-prompt", STEP_SYSTEM if step else DECIDER_SYSTEM, "--tools", ",".join(tools)]
        if step:
            args += ["--max-turns", "1"]
        else:
            args += ["--allowedTools", ",".join(tools)]
        return [*args, "--disallowedTools", "Edit,MultiEdit,Write,NotebookEdit,SendMessage,ListAgents"]

    def summary_args(self, model: str, effort: str) -> list[str]:
        """The summary call (one turn, no tools, no saved session). The text goes on stdin."""
        return [config.CLAUDE, "-p", "--model", model, "--effort", agents.claude_effort(effort), "--output-format", "json",
                "--tools", "", "--no-session-persistence", "--strict-mcp-config", "--max-turns", "1"]

    def compact_args(self, tid: str, t: dict[str, Any], prompt: str) -> list[str]:
        """Claude's own compaction of the thread's conversation, with the board's prompt as the slash command's argument."""
        return [config.CLAUDE, "-p", "/compact " + prompt, "--resume", t["ccid"],
                "--output-format", "stream-json", "--verbose",   # json omits compact_boundary and the per-call usage
                "--settings", self.settings(), "--model", agents.claude_model(tid, t),
                "--effort", agents.thread_effort(tid, t)]     # the thread's own, as its runs get them


ENGINE = Claude()
