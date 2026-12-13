"""Claude Code (`claude -p`), the board's default engine. A thread's run is driven by steer_runner.py (stream-json in and
out, so a message sent while it works goes into the same conversation); a probe is a plain run that answers once.

The command line itself (agents.claude_args, claude_settings, the model and effort routing) still lives in agents.py:
the board's own runs (decision engine, reviews, summaries, the orchestrator's intake) build Claude's command line there
too, and they move in a later step. This driver plans what the board starts for a thread's run."""
import json
import pathlib
import shutil
import sys
from typing import Any

from .. import agents, config
from .base import RunContext, RunPlan
from .caps import CAPS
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
        return RunPlan([sys.executable, "-I", str(config.HERE / self.caps.runner), str(rdir / "run.json")], exe=config.CLAUDE,
                       runner_engine="claude", steer_dir=cfg["steer_dir"], stop_file=cfg["stop_file"], planned=bool(switch))


ENGINE = Claude()
