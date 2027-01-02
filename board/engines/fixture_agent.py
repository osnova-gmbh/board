"""First-class zero-cost replay fixture-agent driver (docs/engines.md).

Runs standalone `fixture_agent.py` behind `steer_runner.py` with the same
subprocess and streaming JSONL interface as real CLIs, plus deterministic
zero-cost `ask()` support for Board's decider and summary loops.
"""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time
import uuid
from typing import Any

from ..core import config
from .base import RunContext, RunPlan
from .caps import CAPS
from .host import AskResult, Completed, Host, Invocation, SessionSpec
from . import limits as recognise
from . import wording

DEFAULT_MODEL = "fixture-mixed"
SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "runners" / "fixture_agent.py"   # the CLI the board ships
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def fixture_settings() -> dict[str, Any]:
    raw = config.setting("fixture_agent", {})
    return raw if isinstance(raw, dict) else {}


def enabled() -> bool:
    """True when fixture-agent is explicitly opted in via env or board-settings.json."""
    env_flag = os.environ.get("BOARD_FIXTURE_AGENT", "").strip().lower()
    if env_flag in _TRUTHY:
        return True
    if env_flag in ("0", "false", "no", "off"):
        return False
    if os.environ.get("BOARD_FIXTURE_CORPUS", "").strip():
        return True
    cfg = fixture_settings()
    if cfg.get("enabled") is True:
        return True
    return config.settings().get("agents") == "fixture-agent"


def command() -> list[str]:
    """Command prefix to launch fixture_agent.py (or BOARD_FIXTURE_AGENT_CMD override)."""
    override = os.environ.get("BOARD_FIXTURE_AGENT_CMD", "").strip()
    if override:
        p = pathlib.Path(override)
        if p.suffix.lower() == ".py":
            return [sys.executable, "-I", str(p)]
        return [override]
    script = config.RUNNERS / "fixture_agent.py"
    if not script.is_file():
        return []
    return [sys.executable, "-I", str(script)]


def model_of(t: dict[str, Any] | None = None) -> str:
    own = config.own_model(t, "fixture-agent")
    if isinstance(own, str) and own.strip():
        return own.strip()
    cfg = fixture_settings()
    m = cfg.get("model") or os.environ.get("BOARD_FIXTURE_MODEL") or DEFAULT_MODEL
    return str(m).strip() or DEFAULT_MODEL


def _load_cli_module() -> Any:
    """Import standalone fixture_agent.py by path for in-process stub decider mode."""
    script = config.RUNNERS / "fixture_agent.py"
    spec = importlib.util.spec_from_file_location("board_fixture_agent_cli", script)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"fixture_agent.py not found at {script}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def args(tid: str, t: dict[str, Any], run_id: str) -> list[str]:
    """Build subprocess argv for a steerable fixture-agent run."""
    cmd = command()
    if not cmd:
        raise RuntimeError("fixture_agent.py was not found in board/runners")
    cfg = fixture_settings()
    sid = str(t.get("fixture_sid") or f"{tid}-{uuid.uuid4().hex[:8]}")
    t["fixture_sid"] = sid
    state_dir = config.DATA / "runs" / "fixture-sessions"
    state_dir.mkdir(parents=True, exist_ok=True)

    argv = [
        *cmd,
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--session", sid,
        "--model", model_of(t),
        "--effort", str(t.get("effort") or "high"),
        "--state-dir", str(state_dir),
    ]
    profile = str(os.environ.get("BOARD_FIXTURE_PROFILE") or cfg.get("profile") or "").strip()
    if profile:
        argv += ["--profile", profile]
    corpus = str(os.environ.get("BOARD_FIXTURE_CORPUS") or cfg.get("corpus") or "").strip()
    if corpus:
        argv += ["--corpus", corpus]
    chaos = str(os.environ.get("BOARD_FIXTURE_CHAOS") or cfg.get("chaos") or "").strip()
    if chaos:
        argv += ["--chaos", chaos]
    turns = os.environ.get("BOARD_FIXTURE_TURNS") or cfg.get("turns")
    if turns is not None and str(turns).isdigit() and int(turns) > 0:
        argv += ["--turns", str(int(turns))]
    payload_bytes = os.environ.get("BOARD_FIXTURE_PAYLOAD_BYTES") or cfg.get("payload_bytes")
    if payload_bytes is not None and str(payload_bytes).isdigit() and int(payload_bytes) > 0:
        argv += ["--payload-bytes", str(int(payload_bytes))]
    delay_ms = os.environ.get("BOARD_FIXTURE_CHUNK_DELAY_MS") or cfg.get("chunk_delay_ms")
    if delay_ms is not None and str(delay_ms).isdigit() and int(delay_ms) > 0:
        argv += ["--chunk-delay-ms", str(int(delay_ms))]
    if t.get("mode"):
        argv += ["--mode", str(t["mode"])]
    return argv


class FixtureAgent:
    caps = CAPS["fixture-agent"]

    def missing(self) -> str:
        """Why fixture-agent cannot run ('' when enabled and available)."""
        if not enabled():
            return "fixture-agent is disabled (set BOARD_FIXTURE_AGENT=1 or fixture_agent.enabled=true)"
        cmd = command()
        if not cmd:
            return "fixture_agent.py was not found"
        exe = cmd[-1] if len(cmd) > 1 and cmd[-1].endswith(".py") else cmd[0]
        if not (pathlib.Path(exe).is_file() or shutil.which(exe)):
            return f"fixture-agent program was not found ({exe})"
        return config.refused_exe(cmd[0])

    def handover(self, thread: dict[str, Any], tid: str = "") -> str:
        from .. import agents
        return agents.takeover(tid, thread, "fixture-agent")

    def plan_run(self, ctx: RunContext) -> RunPlan:
        """Plan a steerable fixture-agent run driven by steer_runner.py."""
        why = self.missing()
        if why:
            raise RuntimeError(why)
        tid, t, run_id = ctx.tid, ctx.thread, ctx.run_id
        text = ctx.text
        if not t.get("fixture_sid") and (t.get("ccid") or t.get("codex_sid") or t.get("pi_sid") or t.get("agy_sid")):
            text = self.handover(t, tid) + "\n\nThe user's message:\n" + text
        rdir = ctx.run_dir()
        (rdir / "steer").mkdir(parents=True, exist_ok=True)
        argv = args(tid, t, run_id)
        cfg = {
            "engine": "fixture-agent",
            "argv": argv,
            "cwd": t["cwd"],
            "text": text,
            "steer_dir": str(rdir / "steer"),
            "stop_file": str(rdir / "stop"),
        }
        (rdir / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        return RunPlan(
            ctx.runner_args(self.caps.runner, rdir / "run.json"),
            exe=argv[0],
            runner_engine="fixture-agent",
            steer_dir=cfg["steer_dir"],
            stop_file=cfg["stop_file"],
        )

    def ask(
        self,
        prompt: str,
        cwd: str,
        *,
        effort: str = "low",
        model: str = "",
        summary_thread: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Deterministic zero-cost decider/summary call (subprocess or fast in-process stub)."""
        from .. import usage

        t0 = time.time()
        why = self.missing()
        if why:
            return "", {"error": why, "secs": 0.0}
        cfg = fixture_settings()
        decider_mode = str(
            os.environ.get("BOARD_FIXTURE_DECIDER_MODE") or cfg.get("decider_mode") or "subprocess"
        ).strip().lower()
        decision_policy = str(
            os.environ.get("BOARD_FIXTURE_DECISION") or cfg.get("decision") or "auto"
        ).strip().lower()
        delay_ms = int(os.environ.get("BOARD_FIXTURE_DECIDER_DELAY_MS") or cfg.get("decider_delay_ms") or 0)
        is_summary = summary_thread is not None and summary_thread != "decider"
        kind = "summary" if is_summary else "decider"
        chosen_model = model or model_of()
        facts = {"engine": "fixture-agent", "model": chosen_model, "effort": effort or "low"}
        call_id = usage.record_call(kind, facts, cwd, summary_thread or "")

        if decider_mode in ("stub", "inprocess", "in-process", "fast"):
            if delay_ms > 0:
                time.sleep(min(delay_ms, 5000) / 1000.0)
            try:
                cli = _load_cli_module()
                final = str(cli.decide_prompt(prompt, mode=decision_policy, summary=is_summary))
            except Exception as exc:
                return "", {"error": type(exc).__name__, "secs": round(time.time() - t0, 3)}
            usage.record_call_cost(call_id, 0.0, "fixture-agent", summary_thread or "")
            return final, {"secs": round(time.time() - t0, 3), "cost_usd": 0.0, "mode": "stub"}

        cmd = [
            *command(),
            "--ask",
            "--output-format", "stream-json",
            "--model", chosen_model,
            "--effort", effort or "low",
            "--decision", decision_policy,
        ]
        if is_summary:
            cmd.append("--summary")
        if delay_ms > 0:
            cmd += ["--decider-delay-ms", str(delay_ms)]
        env = config.clean_env(strip_session=True)
        final = ""
        info: dict[str, Any] = {"cost_usd": 0.0, "mode": "subprocess"}
        try:
            if config.refused_exe(cmd[0]):
                raise RuntimeError(config.refused_exe(cmd[0]))
            res = subprocess.run(
                cmd,
                cwd=cwd or str(config.HERE),
                input=prompt,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            for raw in (res.stdout or "").splitlines():
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    ev = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(ev, dict) and ev.get("event") == "result":
                    body = ev.get("result") or {}
                    if body.get("status", "SUCCESS") == "SUCCESS":
                        final = str(body.get("response") or "")
                    else:
                        info["error"] = str(body.get("error") or body.get("response") or "fixture error")
            if not final and not info.get("error"):
                info["error"] = f"fixture-agent exited with code {res.returncode}" if res.returncode else "fixture-agent gave no answer"
        except Exception as exc:
            info["error"] = type(exc).__name__
        usage.record_call_cost(call_id, 0.0, "fixture-agent", summary_thread or "")
        info["secs"] = round(time.time() - t0, 3)
        return final, info

    def invocation(self, spec: SessionSpec, host: Host) -> Invocation:
        """The standalone one-shot call (host.OneShotDriver): the shipped fixture_agent.py in --ask mode, started by
        this interpreter, the prompt on stdin. Asking for the driver is the opt-in: no board setting is read. The
        decision policy comes from BOARD_FIXTURE_DECISION in the spec's or the host's environment (else auto). Its ask
        mode keeps no conversation, so a spec that asks to resume one is refused."""
        if spec.session_id:
            raise RuntimeError("fixture-agent can't resume a conversation in a one-shot call")
        if not SCRIPT.is_file():
            raise RuntimeError("fixture_agent.py was not found")
        decision = str(spec.env.get("BOARD_FIXTURE_DECISION") or host.environment().get("BOARD_FIXTURE_DECISION")
                       or "auto").strip().lower()
        argv = [sys.executable, "-I", str(SCRIPT), "--ask", "--output-format", "stream-json",
                "--model", spec.model or DEFAULT_MODEL, "--effort", spec.effort or "low", "--decision", decision]
        return Invocation(argv, spec.cwd, stdin=spec.prompt, timeout=spec.timeout)

    def reply(self, spec: SessionSpec, done: Completed) -> AskResult:
        """The reply from fixture_agent.py's result event; it costs nothing."""
        final = ""
        info: dict[str, Any] = {"cost_usd": 0.0, "mode": "subprocess"}
        for raw in (done.stdout or "").splitlines():
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            if isinstance(ev, dict) and ev.get("event") == "result":
                body = ev.get("result")
                body = body if isinstance(body, dict) else {}
                if body.get("status", "SUCCESS") == "SUCCESS":
                    final = str(body.get("response") or "")
                else:
                    final, info["error"] = "", str(body.get("error") or body.get("response") or "fixture error")[:300]
        said = str(info.get("error") or "") or ("" if final else (done.stderr or "").strip()[-300:])
        # a replayed account notice ("You have hit your 5-hour limit, resets 4:30am") is read as the real CLIs are
        when = recognise.notice(said) if said else ""
        if not final and said and (when or wording.SAYS_LIMIT.search(said)):
            info["usage_limit"], info["error"] = when or "unknown time", "usage limit"
        if not final and not info.get("error"):
            info["error"] = f"fixture-agent exited with code {done.returncode}" if done.returncode else "fixture-agent gave no answer"
        return AskResult(final, info)


ENGINE = FixtureAgent()
