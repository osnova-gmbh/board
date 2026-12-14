"""Claude Code (`claude -p`), the board's default engine. A thread's run is driven by steer_runner.py (stream-json in and
out, so a message sent while it works goes into the same conversation); a probe is a plain run that answers once.

The command line itself (agents.claude_args, claude_settings, the model and effort routing) still lives in agents.py:
the board's own runs (decision engine, reviews, summaries, the orchestrator's intake) build Claude's command line there
too, and they move in a later step. This driver plans what the board starts for a thread's run."""
import json
import time
import subprocess
import re
import os
import pathlib
import shutil
import sys
from typing import Any

from .. import agents, config
from .base import RunContext, RunPlan
from .caps import CAPS
from .oneshot import ENGINE_READ_TOOLS
from .wording import SIGNATURES as _WORDING

SIGNATURES = _WORDING["claude"]               # what an account that stops Claude says (engines/wording.py)
MESSAGE_MARK = "\n\nThe user's message:\n"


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
        if t.get("kind") == "probe":
            return RunPlan(argv, prompt=text)
        # steerable: steer_runner.py keeps Claude's stdin open (stream-json input), so a message sent while it
        # works goes into the same conversation instead of stopping the run (board/steer.py)
        rdir = config.DATA / "runs" / f"{tid}-{run_id}"
        (rdir / "steer").mkdir(parents=True, exist_ok=True)
        cfg: dict[str, Any] = {"engine": "claude", "argv": argv, "cwd": t["cwd"], "text": text,
                               "steer_dir": str(rdir / "steer"), "stop_file": str(rdir / "stop")}
        switch = agents.plan_switch(tid, t)       # Opus plans, Sonnet executes: the model from its first file edit
        if switch:
            cfg["switch_model"] = {"to": switch, "at": list(agents.CLAUDE_EDIT_TOOLS),
                                   "shell": list(agents.CLAUDE_SHELL_TOOLS), "writes": agents.SHELL_WRITES,
                                   "writes_raw": agents.SHELL_WRITES_RAW}
        (rdir / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        return RunPlan([sys.executable, "-I", str(config.HERE / self.caps.runner), str(rdir / "run.json")],
                       runner_engine="claude", steer_dir=cfg["steer_dir"], stop_file=cfg["stop_file"], planned=bool(switch))

    def ask(self, prompt: str, cwd: str, *, effort: str = "low", model: str = "") -> tuple[str, dict[str, Any]]:
        """One read-only call (the decision engine's): read-only tools, no saved session, no MCP servers. Returns (final
        text, info): info has secs, cost_usd, and usage_limit and error when it failed."""
        from .. import limits, usage      # (here: these import the board's runs, which import the drivers)
        # low effort, like the decider on Codex and Pi: given, so the call's record says it (Claude never reports it)
        args = [config.CLAUDE, "-p", "--settings", agents.claude_settings(hook=False), "--model", model,
                "--effort", agents.claude_effort(effort), "--output-format", "json",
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
            spent = usage.TokenCount(fresh=True)          # what the call used, for the run ledger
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


ENGINE = Claude()
