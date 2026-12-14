"""Pi (`pi --mode rpc`), driven by steer_runner.py: one session per thread, the board's rules as an appended system
prompt, and the board's gate as an extension (pi_gate.ts), because Pi itself asks nobody before a tool runs."""
import json
import time
import subprocess
import os
import pathlib
import shutil
import sys
import uuid
from typing import Any

from .. import agents, config
from .caps import CAPS
from .wording import SIGNATURES as _WORDING
from .base import RunContext, RunPlan

READ_TOOLS = ("read", "grep", "find", "ls")
THINKING = {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "ultra": "max", "max": "max"}

SIGNATURES = _WORDING["pi"]               # the provider's limit wording (engines/wording.py)


def thinking(e: str) -> str:
    """An effort as pi --thinking takes it (off, minimal, low, medium, high, xhigh)."""
    e = str(e or "").strip().lower()
    return {"max": "xhigh", "ultra": "xhigh", "none": "off"}.get(e, e) if e else "low"




def reply(stdout: str) -> tuple[str, dict[str, Any]]:
    """(final text, info) from `pi -p --mode json` output: the last assistant message's text, the run's cost, and a
    model error (stopReason "error") as the error, read as an account notice when it is one."""
    from .. import continuity as _continuity      # (here: continuity reads this package's wording)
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
    sig = _continuity.classify("pi", info.get("error")) if info.get("error") else {}
    if sig.get("kind") in ("limit", "quota"):
        info["usage_limit"], info["error"] = sig.get("when") or "unknown time", "usage limit"
    elif sig:
        info["account"] = sig["kind"]
    return final, info


def args(tid: str, t: dict[str, Any], run_id: str) -> list[str]:
    """A Pi agent run on the board, driven by steer_runner.py (`--mode rpc`): the thread's own session (one id per
    thread, kept in pi_sid), the board's rules as an appended system prompt, the board's gate as an extension, and no
    project-local Pi resources (a folder could load an extension of its own). The message goes over rpc, never here."""
    cmd = config.pi_command()
    if not cmd:
        raise RuntimeError("pi was not found: install it, or set BOARD_PI to the pi program or its cli.js")
    argv = [*cmd, "--mode", "rpc", "--session-id", t["pi_sid"], "--no-approve",
            "--append-system-prompt", agents.system_file(tid, t, run_id), "-e", str(agents.runtime()[0] / "pi_gate.ts"),
            "--thinking", THINKING.get(str(t.get("effort") or "high"), "high")]
    if config.pi_model(t):
        argv += ["--model", config.pi_model(t)]
    if agents.read_only(t):
        argv += ["--tools", ",".join(READ_TOOLS)]      # it only reads: no shell, no edits
    return argv


class Pi:
    caps = CAPS["pi"]

    def missing(self) -> str:
        """Why Pi can't run on this PC ('' when it can): its program isn't found, or is one the board won't start."""
        cmd = config.pi_command()
        if not cmd:
            return "pi was not found on this PC: install it, or set BOARD_PI to the pi program or its cli.js"
        exe = cmd[-1] if len(cmd) > 1 else cmd[0]        # [node, cli.js]: the script must be there
        if not (pathlib.Path(exe).is_file() or shutil.which(exe)):
            return f"pi was not found on this PC ({exe})"
        return config.refused_exe(cmd[0])

    def handover(self, thread: dict[str, Any], tid: str = "") -> str:
        """First Pi run of a thread a Claude, Codex or Antigravity agent worked on."""
        return agents.takeover(tid, thread, "pi")

    def _runner(self, tid: str, t: dict[str, Any], run_id: str, text: str, **more: Any) -> tuple[RunPlan, pathlib.Path]:
        rdir = config.DATA / "runs" / f"{tid}-{run_id}"
        (rdir / "steer").mkdir(parents=True, exist_ok=True)
        argv = args(tid, t, run_id)
        cfg = {"engine": "pi", "argv": argv, "cwd": t["cwd"], "text": text, **more,
               "steer_dir": str(rdir / "steer"), "stop_file": str(rdir / "stop")}
        (rdir / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        plan = RunPlan([sys.executable, "-I", str(config.HERE / self.caps.runner), str(rdir / "run.json")],
                       exe=argv[0], env=agents.pi_gate(tid, run_id), runner_engine="pi",
                       steer_dir=cfg["steer_dir"], stop_file=cfg["stop_file"])
        return plan, rdir

    def plan_run(self, ctx: RunContext) -> RunPlan:
        """Pi: one session per thread (pi_sid), driven over rpc by steer_runner.py; every tool call passes the board's
        gate (pi_gate.ts, pi_gate.py), which Pi loads as an extension and which gets its rules from the environment."""
        t, text = ctx.thread, ctx.text
        if not t.get("pi_sid"):
            if t.get("ccid") or t.get("codex_sid") or t.get("agy_sid"):   # a thread moved to Pi: where it stands, its history
                text = self.handover(t, ctx.tid) + "\n\nThe user's message:\n" + text
            t["pi_sid"] = str(uuid.uuid4())
        return self._runner(ctx.tid, t, ctx.run_id, text)[0]

    def plan_compact(self, tid: str, t: dict[str, Any], run_id: str, prompt: str) -> RunPlan:
        """Pi's own compaction over rpc (steer_runner.py), in the thread's session, with the board's prompt."""
        return self._runner(tid, t, run_id, "", compact=True, compact_prompt=prompt)[0]

    def ask(self, prompt: str, cwd: str, *, effort: str = "low", model: str = "") -> tuple[str, dict[str, Any]]:
        """One read-only call (the decision engine's; DeepSeek through OpenRouter by default): one print-mode run, no
        saved session, read-only tools, no extensions or skills from the folder. The prompt goes on stdin."""
        from .. import usage      # (here: these import the board's runs, which import the drivers)
        cmd = config.pi_command()
        info: dict[str, Any] = {}
        t0 = time.time()
        if not cmd:
            return "", {"error": "pi was not found", "secs": 0.0}
        args = [*cmd, "-p", "--mode", "json", "--no-session", "--model", (model or config.pi_model()), "--tools", ",".join(READ_TOOLS),
                "--no-extensions", "--no-skills", "--thinking", thinking(effort)]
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
            final, info = reply(r.stdout)
            if not final and not info.get("error"):
                info["error"] = f"pi exited with code {r.returncode}" if r.returncode else "pi gave no answer"
        except Exception as e:
            info["error"] = type(e).__name__
        info["secs"] = round(time.time() - t0, 1)
        return final, info


ENGINE = Pi()
