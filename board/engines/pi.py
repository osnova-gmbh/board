"""Pi (`pi --mode rpc`), driven by steer_runner.py: one session per thread, the board's rules as an appended system
prompt, and the board's gate as an extension (pi_gate.ts), because Pi itself asks nobody before a tool runs."""
import json
import time
import subprocess
import pathlib
import shutil
import uuid
from typing import Any

from .. import agents, capabilities
from ..core import config
from .caps import CAPS
from .host import AskResult, Completed, Host, Invocation, SessionSpec
from . import limits as recognise
from .oneshot import PI_READ_TOOLS, reply, thinking
from .registry import REGISTRY
from .wording import SIGNATURES as _WORDING
from .base import RunContext, RunPlan

READ_TOOLS = ("read", "grep", "find", "ls")
THINKING = {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "ultra": "max", "max": "max"}

SIGNATURES = _WORDING["pi"]               # the provider's limit wording (engines/wording.py)


def args(tid: str, t: dict[str, Any], run_id: str) -> list[str]:
    """A Pi agent run on the board, driven by steer_runner.py (`--mode rpc`): the thread's own session (one id per
    thread, kept in pi_sid), the board's rules as an appended system prompt, the board's gate as an extension, and no
    project-local Pi resources (a folder could load an extension of its own). The message goes over rpc, never here."""
    cmd = config.pi_command()
    if not cmd:
        raise RuntimeError("pi was not found: install it, or set BOARD_PI to the pi program or its cli.js")
    argv = [*cmd, "--mode", "rpc", "--session-id", t["pi_sid"], "--no-approve",
            "--append-system-prompt", agents.system_file(tid, t, run_id), "-e", str(agents.runtime()[0] / agents.GATE_TS),
            "--thinking", THINKING.get(str(t.get("effort") or "high"), "high")]
    if config.pi_model(t):
        argv += ["--model", config.pi_model(t)]
    if agents.read_only(t):
        argv += ["--tools", PI_READ_TOOLS]      # it only reads: no shell, no edits
    if capabilities.enforced(tid, t) and capabilities.loads_no_skills(capabilities.profile_of(t)):
        argv += ["--no-skills"]                 # the capability profile names no skills (a message's links still work)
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

    def _runner(self, ctx: RunContext, text: str, **more: Any) -> tuple[RunPlan, pathlib.Path]:
        from .. import continuity
        tid, t, run_id = ctx.tid, ctx.thread, ctx.run_id
        why = continuity.over_cap("pi", str(t.get("reviewOf") or tid))
        if why:
            raise RuntimeError(why)
        rdir = ctx.run_dir()
        (rdir / "steer").mkdir(parents=True, exist_ok=True)
        argv = args(tid, t, run_id)
        cfg = {"engine": "pi", "argv": argv, "cwd": t["cwd"], "text": text, **more,
               "steer_dir": str(rdir / "steer"), "stop_file": str(rdir / "stop")}
        (rdir / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        plan = RunPlan(ctx.runner_args(self.caps.runner, rdir / "run.json"),
                       exe=argv[0], env=agents.pi_gate(tid, run_id), runner_engine="pi",
                       steer_dir=cfg["steer_dir"], stop_file=cfg["stop_file"])
        return plan, rdir

    def plan_run(self, ctx: RunContext) -> RunPlan:
        """Pi: one session per thread (pi_sid), driven over rpc by steer_runner.py; every tool call passes the board's
        gate (pi_gate.ts, pi_gate.py), which Pi loads as an extension and which gets its rules from the environment."""
        t, text = ctx.thread, ctx.text
        if not t.get("pi_sid"):
            if REGISTRY.has_history(t, self.caps.name):   # a thread moved to Pi: where it stands, its history
                text = self.handover(t, ctx.tid) + "\n\nThe user's message:\n" + text
            t["pi_sid"] = str(uuid.uuid4())
        return self._runner(ctx, text)[0]

    def plan_compact(self, tid: str, t: dict[str, Any], run_id: str, prompt: str) -> RunPlan:
        """Pi's own compaction over rpc (steer_runner.py), in the thread's session, with the board's prompt."""
        return self._runner(RunContext(tid, t, {}, run_id, ""), "", compact=True, compact_prompt=prompt)[0]

    def ask(self, prompt: str, cwd: str, *, effort: str = "low", model: str = "",
            summary_thread: str | None = None) -> tuple[str, dict[str, Any]]:
        """One read-only call (the decision engine's; DeepSeek through OpenRouter by default): one print-mode run, no
        saved session, read-only tools, no extensions or skills from the folder. The prompt goes on stdin."""
        from .. import usage      # (here: these import the board's runs, which import the drivers)
        from .. import continuity
        why = continuity.over_cap("pi", summary_thread or "")
        if why:
            return "", {"error": why, "secs": 0.0}
        cmd = config.pi_command()
        info: dict[str, Any] = {}
        t0 = time.time()
        if not cmd:
            return "", {"error": "pi was not found", "secs": 0.0}
        args = [*cmd, "-p", "--mode", "json", "--no-session", "--model", (model or config.pi_model()), "--tools", PI_READ_TOOLS,
                "--no-extensions", "--no-skills", "--thinking", thinking(effort)]
        if summary_thread is not None:
            args[args.index("--tools")] = "--no-tools"
            args.remove(PI_READ_TOOLS)
        kind = "summary" if summary_thread is not None else "decider"
        facts = usage.facts_of(args)
        call_id = usage.record_call(kind, facts, cwd, summary_thread or "")
        env = config.clean_env(strip_session=True)
        final = ""
        recorded_use = False
        try:
            if config.refused_exe(args[0]):
                raise RuntimeError(config.refused_exe(args[0]))
            r = subprocess.run(args, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=180 if summary_thread is not None else 900, env=env, input=prompt)
            final, info = reply(r.stdout)
            spent = usage.TokenCount(fresh=True)           # what the call used, for the run ledger
            for line in (r.stdout or "").splitlines():
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if isinstance(ev, dict):
                    spent.see(ev)
            if spent.fields().get("use"):
                usage.record_call_use(kind, facts, spent, summary_thread or "", call_id)
                recorded_use = True
            if not final and not info.get("error"):
                info["error"] = f"pi exited with code {r.returncode}" if r.returncode else "pi gave no answer"
        except Exception as e:
            info["error"] = type(e).__name__
        if not recorded_use:
            outcome = "limit" if info.get("usage_limit") else ("error" if info.get("error") else "empty")
            usage.record_call_end(call_id, kind, facts, outcome=outcome, reason=str(info.get("error") or ""), thread=summary_thread or "")
        usage.record_call_cost(call_id, info.get("cost_usd"), "pi", summary_thread or "")
        info["secs"] = round(time.time() - t0, 1)
        return final, info

    def invocation(self, spec: SessionSpec, host: Host) -> Invocation:
        """The standalone one-shot call (host.OneShotDriver): one `pi -p --mode json` run, no saved session, read-only
        tools, no extensions or skills from the folder, the prompt on stdin. The program comes from the host: BOARD_PI
        in its environment (Pi's cli.js, started with node, or a program), else `pi` on its PATH. A spec without a model
        leaves Pi its own. Pi's print mode keeps no conversation, so a spec that asks to resume one is refused."""
        if spec.session_id:
            raise RuntimeError("pi can't resume a conversation in a one-shot call")
        raw = str(host.environment().get("BOARD_PI") or "").strip() or host.which("pi")
        if not raw:
            raise RuntimeError("pi was not found on this PC")
        if pathlib.Path(raw).suffix.lower() in (".js", ".cjs", ".mjs"):
            node = host.which("node")
            if not node:
                raise RuntimeError("node was not found on this PC (BOARD_PI names Pi's cli.js)")
            cmd = [node, raw]
        else:
            cmd = [raw]
        argv = [*cmd, "-p", "--mode", "json", "--no-session", *(["--model", spec.model] if spec.model else []),
                "--tools", PI_READ_TOOLS, "--no-extensions", "--no-skills", "--thinking", thinking(spec.effort)]
        return Invocation(argv, spec.cwd, stdin=spec.prompt, timeout=spec.timeout)

    def reply(self, spec: SessionSpec, done: Completed) -> AskResult:
        """The reply from `pi -p --mode json`: the last assistant message's text, the run's cost, and a model error
        (stopReason "error") as the error, read as a usage limit or an account notice when it is one."""
        final, cost = "", 0.0
        info: dict[str, Any] = {}
        for line in (done.stdout or "").splitlines():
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
        sig = recognise.classify("pi", info.get("error")) if info.get("error") else {}
        if sig.get("kind") in ("limit", "quota"):
            info["usage_limit"], info["error"] = sig.get("when") or "unknown time", "usage limit"
        elif sig:
            info["account"] = sig["kind"]
        if not final and not info.get("error"):
            info["error"] = f"pi exited with code {done.returncode}" if done.returncode else "pi gave no answer"
        return AskResult(final, info)


ENGINE = Pi()
