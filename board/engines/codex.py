"""Codex (`codex exec`, or `codex app-server` through codex_runner.py when the thread is steerable). Every Codex run
the board starts has the board's command check: Codex's own hook (hooks.PreToolUse, set with -c for this run only) starts
pi_gate.py --codex before every shell command and patch (agents.codex_gate)."""
import json
import threading
import time
import subprocess
import os
import pathlib
import shutil
import sys
from typing import Any

from .. import agents, capabilities, compaction
from ..core import config
from .base import RunContext, RunPlan, kill_child_tree
from .caps import CAPS, CODEX
from .host import AskResult, Completed, Host, Invocation, SessionSpec
from . import limits as recognise
from .text import usage_limit_at
from . import wording
from .wording import SIGNATURES as _WORDING

SIGNATURES = _WORDING["codex"]                # what an account that stops Codex says (engines/wording.py)
MESSAGE_MARK = "\n\nThe user's message:\n"
# A read-only one-shot call asks nobody and leaves its sandbox for nothing: without approval_policy=never, a user's
# approvals_reviewer = "auto_review" approved a write outside `-s read-only` (a live call created a file, 30 Dec).
NO_ESCALATION = ["-c", "approval_policy=never", "-c", "sandbox_mode=read-only"]


class Codex:
    caps = CAPS["codex"]

    def missing(self) -> str:
        """Why Codex can't run on this PC ('' when it can): its program isn't found, or is one the board won't start."""
        exe = agents.find_codex()
        if not (pathlib.Path(exe).is_file() or shutil.which(exe)):
            return "codex was not found on this PC"
        return config.refused_exe(exe)

    def transcript(self, sid: str | None) -> str:
        return agents.codex_session_file(sid)

    def handover(self, thread: dict[str, Any], tid: str = "") -> str:
        """First Codex run of a thread another agent worked on (its own format, with the history files it can read)."""
        return agents.codex_handover(tid, thread)

    def plan_run(self, ctx: RunContext) -> RunPlan:
        """The thread's model (or the board's codex_model setting), its reasoning effort, the fast tier, the board's
        command check, and Codex's own automatic reviewer. A steerable thread runs through codex_runner.py (messages
        sent while it works go into the turn); any other run is a plain `codex exec`. A read-only thread (plan mode, a
        probe in its parent's folder) runs in Codex's read-only sandbox, steerable or not."""
        tid, t, run_id = ctx.tid, ctx.thread, ctx.run_id
        agents.owner_access(str(t.get("cwd") or ""))     # what its sandbox user writes stays readable to the board
        text = ctx.rules
        if not t.get("codex_sid"):
            text += "\n\n" + self.handover(t, tid)
        text += MESSAGE_MARK + ctx.text
        refs = agents.skill_refs(t, ctx.message["text"])         # "/assess-repo" in the message links that skill
        if capabilities.enforced(tid, t):                       # what the thread's capability profile lets it load
            refs = capabilities.skills_allowed(capabilities.profile_of(t), refs)
        native = t.get("steering") and not agents.codex_read_only(t)
        if refs and not native:               # `codex exec` takes text only: point at the skill files
            text += config.skills.link_text(refs)
        gate = agents.codex_gate(tid, run_id)            # every run has the board's command check, read-only or not
        pathlib.Path(gate["alive"]).parent.mkdir(parents=True, exist_ok=True)
        if native:     # (the steerable runner's sandbox is workspace-write)
            rdir = ctx.run_dir()
            (rdir / "steer").mkdir(parents=True, exist_ok=True)
            cfg = self._config(t, text, rdir, skills=refs, gate=gate["args"], alive=gate["alive"])
            (rdir / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
            return RunPlan(ctx.runner_args(self.caps.runner, rdir / "run.json"),
                           exe=cfg["codex"], env=gate["env"], runner_engine="codex", codex_config=cfg,
                           steer_dir=cfg["steer_dir"], stop_file=cfg["stop_file"])
        # ORCH's board view can exceed Windows' command line limit. exec and exec resume both read "-" from stdin.
        argv = agents.codex_exec_args(t, config.codex_model(t), "-", gate["args"])
        return RunPlan(argv, prompt=text, env=gate["env"])

    @staticmethod
    def set_title(sid: str, title: str) -> bool:
        """Name a persisted session without starting a turn. Wait for the initialize reply before requesting the rename."""
        exe = agents.find_codex()
        if config.refused_exe(exe):
            return False
        with subprocess.Popen([exe, "app-server"], cwd=config.HERE, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, env=config.clean_env(strip_session=True),
                              start_new_session=os.name != "nt") as server:
            timer = threading.Timer(20, kill_child_tree, args=(server,))
            timer.start()
            try:
                def send(packet: dict[str, Any]) -> None:
                    if server.stdin is None:
                        raise BrokenPipeError("no Codex input stream")
                    server.stdin.write(json.dumps(packet).encode() + b"\n")
                    server.stdin.flush()

                def request(i: int, method: str, params: dict[str, Any]) -> bool:
                    if server.stdout is None:
                        return False
                    send({"id": i, "method": method, "params": params})
                    for line in server.stdout:
                        event = json.loads(line)
                        if event.get("id") == i and "method" not in event:
                            return "result" in event and "error" not in event
                    return False

                if not request(1, "initialize", {"clientInfo": {"name": "board", "version": "1"}}):
                    return False
                send({"method": "initialized"})
                return request(2, "thread/name/set", {"threadId": sid, "name": title})
            finally:
                timer.cancel()
                if server.stdin:
                    try:
                        server.stdin.close()
                    except OSError:
                        pass
                try:
                    server.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    kill_child_tree(server)

    def plan_compact(self, tid: str, t: dict[str, Any], run_id: str, prompt: str) -> RunPlan:
        """Codex's own compaction in the thread's session (the app-server's thread/compact), with the board's prompt."""
        rdir = config.DATA / "runs" / f"{tid}-{run_id}"
        (rdir / "steer").mkdir(parents=True, exist_ok=True)
        cfg = self._config(t, "", rdir, compact=True, compact_prompt=prompt)
        (rdir / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        return RunPlan([sys.executable, "-I", str(config.RUNNERS / self.caps.runner), str(rdir / "run.json")])

    @staticmethod
    def _config(t: dict[str, Any], text: str, rdir: pathlib.Path, **more: Any) -> dict[str, Any]:
        """The runner's run.json: codex_runner.py reads it."""
        cfg_extra = list(more.pop("config", None) or [])
        if not more.get("compact"):
            cfg_extra.extend(compaction.codex_config_kv(t))
        out: dict[str, Any] = {"codex": agents.find_codex(), "cwd": t["cwd"], "sid": t.get("codex_sid"), "model": config.codex_model(t),
                "effort": agents.codex_effort(agents.thread_codex_effort(t, config.codex_model(t))), "tier": agents.tier_of(t), "dirs": config.codex_dirs(t), "text": text,
                "steer_dir": str(rdir / "steer"), "stop_file": str(rdir / "stop"), **more}
        if cfg_extra:
            out["config"] = cfg_extra
        return out

    def ask(self, prompt: str, cwd: str, *, effort: str = "low", model: str = "",
            summary_thread: str | None = None) -> tuple[str, dict[str, Any]]:
        """One read-only call (the decision engine's): read-only sandbox. Returns (final text, info)."""
        from .. import usage      # (here: these import the board's runs, which import the drivers)
        model = (model or config.codex_model())
        args = [agents.find_codex(), "exec", "--json", *(["-m", model] if model else []), "-c", f"model_reasoning_effort={agents.codex_effort(effort)}",
                "--skip-git-repo-check", *NO_ESCALATION, "-s", "read-only", "-C", cwd, "--ephemeral", "-"]
        facts: dict[str, Any] = dict(usage.facts_of(args))
        env = config.clean_env(strip_session=True)
        final, info, t0 = "", {}, time.time()
        spent = usage.TokenCount(fresh=True, engine=CODEX, model=model, service_tier="normal", at=t0)
        try:
            if config.refused_exe(args[0]):
                raise RuntimeError(config.refused_exe(args[0]))
            r = subprocess.run(args, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=180 if summary_thread is not None else 900, env=env, input=prompt)
            for line in r.stdout.splitlines():
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                it = ev.get("item") or {}
                if ev.get("type") == "item.completed" and it.get("type") == "agent_message" and it.get("text"):
                    final = it["text"]
                if ev.get("type") == "turn.completed" and isinstance(ev.get("usage"), dict):
                    info["usage"] = ev["usage"]
                if ev.get("type") == "result" and ev.get("total_cost_usd") is not None:
                    info["cost_usd"] = ev["total_cost_usd"]
                if ev.get("type") == "thread.started" and ev.get("thread_id"):
                    # what Codex's session file says the call ran with (the run is over: its file is complete)
                    facts["reported"] = usage.codex_reported(str(ev["thread_id"]))
            if facts.get("reported", {}).get("model"):
                spent.model_hint = facts["reported"]["model"]
            if "usage" in info:
                spent.see({"type": "turn.completed", "usage": info["usage"]})
            if not final:
                # no reply: say why if Codex did (the account's usage limit, or its exit code)
                tail = (r.stdout or "")[-8000:] + "\n" + (r.stderr or "")[-8000:]
                limit = usage_limit_at(tail)
                if limit or wording.SAYS_USAGE_LIMIT.search(tail):
                    info["usage_limit"], info["error"] = limit or "unknown time", "usage limit"
                elif r.returncode:
                    info["error"] = f"codex exited with code {r.returncode}"
        except Exception as e:
            info["error"] = type(e).__name__
        kind = "summary" if summary_thread is not None else "decider"
        call_id = usage.record_call(kind, facts, cwd, summary_thread or "")
        if spent.fields().get("use"):
            usage.record_call_use(kind, facts, spent, summary_thread or "", call_id)
        else:
            outcome = "limit" if info.get("usage_limit") else ("error" if info.get("error") else "empty")
            usage.record_call_end(call_id, kind, facts, outcome=outcome, reason=str(info.get("error") or ""), thread=summary_thread or "")
        info["secs"] = round(time.time() - t0, 1)
        return final, info

    def invocation(self, spec: SessionSpec, host: Host) -> Invocation:
        """The standalone one-shot call (host.OneShotDriver): `codex exec --json` in Codex's read-only sandbox, no saved
        session, the prompt on stdin ("-"). The program comes from the host, never from the board's settings; a spec
        without a model leaves Codex its own. A spec with a session_id resumes that session, still read-only."""
        exe = host.which("codex")
        if not exe:
            raise RuntimeError("codex was not found on this PC")
        argv = [exe, "exec", *(["resume", spec.session_id] if spec.session_id else []), "--json",
                *(["-m", spec.model] if spec.model else []),
                "-c", f"model_reasoning_effort={agents.codex_effort(spec.effort)}", "--skip-git-repo-check",
                *NO_ESCALATION]
        if spec.session_id:
            argv += ["-"]               # exec resume takes no -s/-C: the sandbox by config (NO_ESCALATION)
        else:
            argv += ["-s", "read-only", "-C", spec.cwd, "--ephemeral", "-"]
        return Invocation(argv, spec.cwd, stdin=spec.prompt, timeout=spec.timeout)

    def reply(self, spec: SessionSpec, done: Completed) -> AskResult:
        """The reply from `codex exec --json`: the last agent message, the turn's token use and cost, and a usage limit
        or an account notice as the error."""
        final, info = "", {}
        failed = ""                       # why the turn failed, when Codex said so (turn.failed)
        for line in (done.stdout or "").splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            it = ev.get("item")
            it = it if isinstance(it, dict) else {}
            if ev.get("type") == "item.completed" and it.get("type") == "agent_message" and it.get("text"):
                final = str(it["text"])
            if ev.get("type") == "turn.completed" and isinstance(ev.get("usage"), dict):
                info["usage"] = ev["usage"]
            if ev.get("type") == "turn.failed":
                err = ev.get("error")
                failed = str((err.get("message") if isinstance(err, dict) else err) or "codex turn failed")
            if ev.get("type") == "result" and ev.get("total_cost_usd") is not None:
                info["cost_usd"] = ev["total_cost_usd"]
        if failed or done.returncode:
            final = ""                    # a turn that failed is no answer, whatever it said before it failed
        if not final:
            tail = (done.stdout or "")[-8000:] + "\n" + (done.stderr or "")[-8000:]
            limit = usage_limit_at(tail)
            sig = recognise.classify("codex", failed or (done.stderr or "").strip())
            if limit or wording.SAYS_USAGE_LIMIT.search(tail) or sig.get("kind") in ("limit", "quota"):
                info["usage_limit"], info["error"] = limit or sig.get("when") or "unknown time", "usage limit"
            else:
                if sig:
                    info["account"] = sig["kind"]
                info["error"] = (failed[:300] if failed else f"codex exited with code {done.returncode}" if done.returncode
                                 else "codex gave no answer")
        return AskResult(final, info)

    def exec_args(self, t, model: str, text: str, gate: list[str] | None = None) -> list[str]:
        """`codex exec` for a thread's run. The board is the one decider of what a step may do, so Codex's own layers are
        set to ask nothing and overrule nothing: approval_policy=never (no approval question, and no reviewer model deciding
        one), the sandbox the board picks (read-only for a read-only thread, also when it resumes, and without extra writable
        folders: moved to Codex (continuity) it must stay read-only; workspace-write otherwise), and --ignore-rules (a user's
        own execpolicy .rules never loosen or tighten what the board decided). What needs more than the sandbox gives fails
        inside it: `codex exec` cannot ask anybody, and a thread that is steerable runs through codex_runner.py instead, which
        answers such a request through the board's check.
        gate: the board's command check for the run (codex_gate()["args"]); every run of a thread has it."""
        ro = agents.codex_read_only(t)
        args = [agents.find_codex(), "exec"] + (["resume", t["codex_sid"]] if t.get("codex_sid") else [])
        args += ["--json", *(["-m", model] if model else []),
                 "-c", f"model_reasoning_effort={agents.codex_effort(agents.thread_codex_effort(t, model))}",
                 *(["-c", f"service_tier={tier}"] if (tier := agents.tier_of(t)) else []),
                 "--skip-git-repo-check", *(gate or []), "-c", "approval_policy=never", "--ignore-rules",
                 *(agents.CODEX_READ_ONLY if ro else ["-c", "sandbox_mode=workspace-write"])]
        if not t.get("codex_sid"):
            args += ["-s", "read-only" if ro else "workspace-write", "-C", t["cwd"]]
            for d in ([] if ro else config.codex_dirs(t)):
                args += ["--add-dir", d]
        args += compaction.codex_cli_args(t)
        return [*args, text]




    def gate(self, tid: str, run_id: str) -> dict[str, Any]:
        """What a Codex run needs for the board's command check: {"args": the options for `codex exec` and `codex app-server`,
        "env": the rules (BOARD_PI_GATE, as for Pi), "alive": the file the check touches at every call}. Codex's own hook
        (hooks.PreToolUse, given with -c for this run only, never saved) starts agents.pi_gate.py with --codex before every shell
        command and every patch: the same command check and file checks as Pi's and Antigravity's, and a step someone else
        decides goes to the board through the permission bridge. The hook can only say no, so the check asks for itself.
        --dangerously-bypass-hook-trust: Codex runs only hooks it was told to trust, and this one is the board's own, named
        by the command line; features.hooks is set because the user's own config may switch hooks off."""
        folder, _ = agents.runtime()
        run_folder = config.DATA / "runs" / f"{tid}-{run_id}"
        run_folder.mkdir(parents=True, exist_ok=True)
        (run_folder / agents.CODEX_EXPECTED).write_text("1", encoding="utf-8")      # the board watches this run for the check's sign of life
        cmd = (f'"{sys.executable}" {" ".join(agents.PY_FLAGS)} -c "{agents.LAUNCH_CODEX_GATE}" "{folder / agents.GATE}" '
               f'{agents.runtime_sha(agents.GATE)} --codex')
        if os.name == "nt":
            cmd = "& " + cmd                       # Codex starts a hook's command in PowerShell there
        hook = f"hooks.PreToolUse=[{{hooks=[{{type=\"command\",command={json.dumps(cmd)},timeout={agents.CARD_LIMIT_MS // 1000}}}]}}]"
        return {"args": ["-c", "features.hooks=true", "--dangerously-bypass-hook-trust", "-c", hook],
                "env": agents.pi_gate(tid, run_id), "alive": str(config.DATA / "runs" / f"{tid}-{run_id}" / agents.CODEX_ALIVE)}

    def review_args(self, rt: dict[str, Any], t: dict[str, Any], model: str, effort: str, prompt: str) -> list[str]:
        """An independent review on Codex: a full agent like the threads, in the reviewed thread's folder (rt: the review
        thread, t: the reviewed one)."""
        agents.owner_access(str(t["cwd"]))               # what its sandbox user writes stays readable to the board
        return [agents.find_codex(), "exec", "--json", *(["-m", model] if model else []),
                "-c", f"model_reasoning_effort={effort}",
                *(["-c", f"service_tier={tier}"] if (tier := agents.tier_of(rt)) else []),
                "--skip-git-repo-check", "-s", "read-only" if agents.read_only(rt) or agents.read_only(t) else "workspace-write", "-C", t["cwd"], prompt]


ENGINE = Codex()
