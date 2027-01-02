"""Antigravity (the `agy` CLI), driven by steer_runner.py in print mode with stream-json in and out: the thread's
conversation (agy_sid) is resumed, the board's gate is agy's own PreToolUse hook, and, because agy has no system-prompt
flag, the board's rules go with each message."""
import json
import pathlib
import re
import subprocess
import sys
from typing import Any

from .. import agents
from ..core import config
from .base import RunContext, RunPlan
from . import gate as launcher
from .git import GIT_SAFE
from .caps import CAPS
from .host import AskResult, Completed, Host, Invocation, SessionSpec
from . import limits as recognise
from .registry import REGISTRY
from .wording import SIGNATURES as _WORDING

EFFORT = {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "ultra": "max", "max": "max"}
MODEL_EFFORT = re.compile(r"-(?:none|low|medium|high|xhigh|max)$")
GATE_DIR = "agy-gate"          # the run's folder that holds the board's hook for agy (.agents/hooks.json)
# How agy starts the board's check: like Pi's gate, Python runs the runtime copy of pi_gate.py only when its sha256 is
# the one the board started with; a changed copy denies the call. agy reads the hook's command as one command line, so
# the code holds no double quotes, and the reason no apostrophe.
LAUNCH_GATE = launcher.AGY

SIGNATURES = _WORDING["antigravity"]     # agy's limit wording (engines/wording.py)


def gate(tid: str, run_id: str, run_dir: pathlib.Path | None = None) -> str:
    """Write the run's hook file for agy and return its folder. agy loads hooks from every folder of its workspace
    (.agents/hooks.json): the board hands this folder over with --add-dir, so nothing is written into the thread's own
    project. Every tool call goes to pi_gate.py (its agy form), which reads its rules from BOARD_PI_GATE (pi_gate())."""
    folder, _ = agents.runtime()
    gate = (config.DATA / "runs" / f"{tid}-{run_id}" if run_dir is None else run_dir) / GATE_DIR
    (gate / ".agents").mkdir(parents=True, exist_ok=True)
    cmd = (f'"{sys.executable}" {" ".join(agents.PY_FLAGS)} -c "{LAUNCH_GATE}" "{folder / agents.GATE}" '
           f'{agents.runtime_sha(agents.GATE)} --agy')
    hooks = {"board": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": cmd,
                                                                  "timeout": agents.CARD_LIMIT_MS // 1000}]}]}}
    (gate / ".agents" / "hooks.json").write_text(json.dumps(hooks, indent=1), encoding="utf-8")
    return str(gate)


def args(tid: str, t: dict[str, Any], run_id: str, run_dir: pathlib.Path | None = None) -> list[str]:
    """An Antigravity agent run on the board, driven by steer_runner.py: agy in print mode with stream-json in and out
    (one user line per message, one result per turn), the thread's conversation (agy_sid) resumed, and the board's gate
    as a hook on every tool call. No --dangerously-skip-permissions: the gate approves what the user's policy allows.
    The board's rules go with the message (agy has no system-prompt flag); the message goes on stdin, never here."""
    agy = config.agy_command()
    if not agy:
        raise RuntimeError("agy (the Antigravity CLI) was not found: install it, or set BOARD_AGY to agy.exe")
    read_only = agents.read_only(t)
    # --disable-slash-commands keeps a message that starts with /name text, never an agy command. agy ignores
    # --mode plan while it is set ("warning: --mode plan has no effect while slash command expansion is disabled.",
    # 26-27 Dec: every Antigravity review ran with plan mode off), so a read-only run leaves it out: plan mode wins,
    # and the runner keeps a leading "/" of a message text (steer_runner.AgyAdapter)
    args = [agy, "--input-format", "stream-json", "--output-format", "stream-json",
            *([] if read_only else ["--disable-slash-commands"]), "--add-dir", gate(tid, run_id, run_dir)]
    if t.get("agy_sid"):
        args += ["--conversation", t["agy_sid"]]
    model = config.agy_model(t)
    if model:
        args += ["--model", model]
    if not MODEL_EFFORT.search(model):
        # a slug that ends in its effort ("gemini-4-hydrogen-low") takes no --effort: agy refuses the two together
        args += ["--effort", EFFORT.get(str(t.get("effort") or "high"), "high")]
    cwd = str(t.get("cwd") or "").strip()
    allow: list[str] = []
    deny: list[str] = []
    if read_only:
        args += ["--mode", "plan"]                         # it only reads and plans
        deny += list(READ_ONLY_DENY_ACTIONS)               # and, should plan mode ever be off again, still writes nothing
    else:
        dirs = git_dirs(cwd)
        if dirs:
            # agy's terminal sandbox (when the user turned it on) keeps commands out of .git, so a thread could not
            # commit (agy 1.5.30, 12 Dec). This run, and only this run, may write the git folders of its own folder:
            # a session setting, never saved to the user's agy settings; the sandbox stays on for everything else.
            # Never the parts of them that make git run a program (hooks, and config: core.hooksPath, aliases,
            # fsmonitor): agy's deny wins over its allow (a real run: commit worked, both writes "Access denied")
            allow += [f"write_file({d})" for d in dirs]
            deny += [f"write_file({d}/{part})" for d in dirs for part in GIT_RUNS_PROGRAMS]
        safe = r"[^;&|`$<>\r\n]"
        # agy's terminal sandbox blocks unsandboxed network/credential CLIs, and headless -p= auto-denies them unless
        # allowlisted in session settings (even after pi_gate.py approves them). On Windows shells (agy 1.5.8+),
        # command() requires exact matches unless regex: is used across the full line. Allow single-command gh
        # invocations with no shell metacharacters so pi_gate.py (--agy PreToolUse) remains the sole policy gate.
        allow.append(f"command(regex:gh([.]exe)? {safe}+)")
        if tid == "ORCH":
            # Scope ORCH's localhost curl allowlist strictly to this Board's API with no shell metacharacters;
            # pi_gate.py (--agy PreToolUse) still parses and validates every curl invocation.
            url = rf"http://127[.]0[.]0[.]1:{config.PORT}/api/[A-Za-z0-9_./?=%+-]+"
            allow.append(f"command(regex:curl([.]exe)? ({safe}* )?[\"']?{url}[\"']?( {safe}*)?)")
    rules: dict[str, Any] = {"permissions": {"allow": allow, "deny": deny}}
    if cwd:
        # Trust only this thread's own folder for this session only (never saved to the user's agy settings).
        rules["trustedWorkspaces"] = [cwd]
    if cwd or allow or deny:
        args += ["--settings", json.dumps(rules)]
    return [*args, "-p="]           # print mode, the prompt on stdin ("-p" alone would take the next flag as its prompt)


GIT_RUNS_PROGRAMS = ("hooks", "config", "config.worktree")   # in a git folder: what makes git run a program
GIT_READ_DENY_PARTS = ("config", "config.worktree")          # may hold embedded remote credentials/tokens
# Valid agy permission action(target) rules (agy 1.6.x ignores bare names like "read_file" or "*").
# Keep legacy write(*)/edit(*) alongside write_file(*) so writes, edits, commands, URLs and MCP tools stay denied.
DECIDER_DENY_ACTIONS = ("command(*)", "write_file(*)", "write(*)", "edit(*)", "read_url(*)", "execute_url(*)", "mcp(*)")
READ_ONLY_DENY_ACTIONS = ("write_file(*)", "write(*)", "edit(*)")   # a read-only run (a review, plan mode): no file writes
PROMPT_ONLY_DENY_ACTIONS = ("read_file(*)", *DECIDER_DENY_ACTIONS)


def git_dirs(cwd: str) -> list[str]:
    """The git folders a thread's folder commits into: its own (.git, or .git/worktrees/<name> for a worktree) and the
    repository's shared one, as absolute paths with forward slashes; [] when the folder is no git repository."""
    if not cwd or not pathlib.Path(cwd).is_dir():
        return []
    try:
        r = subprocess.run(["git", "-C", cwd, *GIT_SAFE, "rev-parse", "--absolute-git-dir", "--git-common-dir"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
    except (OSError, subprocess.SubprocessError):
        return []
    lines = [x.strip() for x in r.stdout.splitlines() if x.strip()] if r.returncode == 0 else []
    out: list[str] = []
    for x in lines[:2]:
        p = pathlib.Path(x) if pathlib.Path(x).is_absolute() else pathlib.Path(cwd) / x
        s = str(p.resolve()).replace("\\", "/")
        if s not in out:
            out.append(s)
    return out


def _trusted_gitdir(dotgit: pathlib.Path, gdir: pathlib.Path) -> str:
    """What the folder a .git file names is, when git itself made it so: "worktree" when it is <common>/worktrees/<name>
    and its own gitdir file names this .git file back; "submodule" when it is inside the .git/modules folder of a
    repository above this one; '' for anything else (a .git file anybody can write must not open an unrelated folder)."""
    if not gdir.is_dir():
        return ""
    back = gdir / "gitdir"
    if gdir.parent.name == "worktrees" and back.is_file():
        try:
            named = pathlib.Path(back.read_text(encoding="utf-8", errors="replace").strip())
            named = named if named.is_absolute() else gdir / named      # worktree.useRelativePaths
            if named.resolve() == dotgit.resolve():
                return "worktree"
        except OSError:
            return ""
    for above in dotgit.parent.parents:
        modules = above / ".git" / "modules"
        try:
            if modules.is_dir() and not (above / ".git").is_symlink() and gdir.is_relative_to(modules.resolve()):
                return "submodule"
        except OSError:
            continue
    return ""


def _git_read_targets(cwd: str) -> tuple[list[str], list[str]]:
    """Scoped read_file(<path>) allow/deny rules for a repository's git metadata (HEAD, refs, logs), resolved directly
    on disk without spawning git. Ordinary workspace files are already readable via trustedWorkspaces without granting
    broad read_file(<cwd>), which would weaken agy's built-in secret/credential protections."""
    if not cwd:
        return [], []
    try:
        here = pathlib.Path(cwd).resolve()
    except OSError:
        return [], []
    if not here.is_dir():
        return [], []
    allow: list[str] = []
    dirs: list[str] = []
    for parent in (here, *here.parents):
        dotgit = parent / ".git"
        if dotgit.is_dir():
            if dotgit.is_symlink():
                break                      # a .git folder that points elsewhere: no grant
            try:
                dirs.append(str(dotgit.resolve()).replace("\\", "/"))
            except OSError:
                pass
            break
        if dotgit.is_file():
            allow.append(f"read_file({str(dotgit).replace(chr(92), '/')})")
            try:
                lines = dotgit.read_text(encoding="utf-8", errors="replace").splitlines()
                first = lines[0].strip() if lines else ""
            except OSError:
                first = ""
            if first.lower().startswith("gitdir:"):
                raw = first.split(":", 1)[1].strip()
                gdir = pathlib.Path(raw)
                if not gdir.is_absolute():
                    gdir = parent / gdir
                try:
                    gdir_res = gdir.resolve()
                except OSError:
                    break
                kind = _trusted_gitdir(dotgit, gdir_res)
                if not kind:
                    break                  # a .git file naming a folder that is no worktree or submodule of it: no grant
                dirs.append(str(gdir_res).replace("\\", "/"))
                commondir_file = gdir_res / "commondir"
                if kind == "worktree" and commondir_file.is_file():
                    try:
                        raw_common = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
                    except OSError:
                        raw_common = ""
                    if raw_common:
                        cdir = pathlib.Path(raw_common)
                        if not cdir.is_absolute():
                            cdir = gdir_res / cdir
                        try:
                            cdir_res = cdir.resolve()
                            # a worktree's shared folder is the one that holds it (<common>/worktrees/<name>)
                            cdir_s = str(cdir_res).replace("\\", "/")
                            if cdir_res == gdir_res.parent.parent and cdir_s not in dirs:
                                dirs.append(cdir_s)
                        except OSError:
                            pass
            break
    for d in dirs:
        rule = f"read_file({d})"
        if rule not in allow:
            allow.append(rule)
    deny = [f"read_file({d}/{part})" for d in dirs for part in GIT_READ_DENY_PARTS]
    return allow, deny


def decider_permissions(cwd: str) -> dict[str, list[str]]:
    """Read-only agy session permissions for decider calls: allow scoped git metadata reads inside the thread's
    repository/worktree while keeping commands, writes, edits, network/MCP tools, git configs and secret files denied."""
    allow, git_deny = _git_read_targets(cwd)
    return {"allow": allow, "deny": [*DECIDER_DENY_ACTIONS, *git_deny]}


def transcript(sid: str | None) -> str:
    """agy's full log of a conversation (~/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/), or ''."""
    if not sid or not re.fullmatch(r"[0-9a-fA-F-]{8,64}", sid):
        return ""
    p = (pathlib.Path.home() / ".gemini" / "antigravity-cli" / "brain" / sid / ".system_generated" / "logs"
         / "transcript_full.jsonl")
    return str(p) if p.is_file() else ""


MESSAGE_MARK = "\n\nThe user's message:\n"       # where the rules end and the message begins in the text


class Antigravity:
    caps = CAPS["antigravity"]

    def missing(self) -> str:
        """Why agy can't run on this PC ('' when it can): its program isn't found, or is one the board won't start."""
        agy = config.agy_command()
        if not agy:
            return "agy (the Antigravity CLI) was not found on this PC: install it, or set BOARD_AGY to agy.exe"
        return config.refused_exe(agy)

    def _run_ask(
        self,
        agy: str,
        prompt: str,
        cwd: str,
        *,
        kind: str,
        summary_thread: str,
        perms: dict[str, list[str]],
        prefix: str,
    ) -> tuple[str, dict[str, Any], list[Any]]:
        """Execute one headless agy stream-json turn and return (response, info, denied_actions)."""
        from .. import continuity, usage
        settings: dict[str, Any] = {"permissions": perms}
        if cwd:
            settings["trustedWorkspaces"] = [cwd]
        cmd = [agy, "--input-format", "stream-json", "--output-format", "stream-json",
               "--disable-slash-commands", "--settings", json.dumps(settings), "-p="]
        facts = usage.facts_of(cmd)
        call_id = usage.record_call(kind, facts, cwd, summary_thread)
        line = json.dumps({"event": "user", "message": {"content": prefix + prompt}})
        try:
            result = subprocess.run(cmd, cwd=cwd, input=line + "\n", capture_output=True, timeout=180,
                                    text=True, encoding="utf-8", errors="replace",
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired) as exc:
            usage.record_call_end(call_id, kind, facts, outcome="error", reason=type(exc).__name__, thread=summary_thread)
            return "", {"error": type(exc).__name__}, []
        err_text = ""
        denied: list[Any] = []
        spent = usage.TokenCount(fresh=True)
        for raw in (result.stdout or "").splitlines():
            if not raw.strip():
                continue
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            if ev.get("event") == "result":
                body = ev.get("result") or {}
                u = body.get("usage") if isinstance(body.get("usage"), dict) else (
                    ev.get("usage") if isinstance(ev.get("usage"), dict) else None)
                if isinstance(u, dict) and u:
                    spent.see({"type": "result", "model": str(body.get("model") or facts.get("model") or ""), "usage": u})
                if body.get("status", "SUCCESS") == "SUCCESS":
                    resp = str(body.get("response") or "")
                    if resp.strip():
                        if spent.fields().get("use"):
                            usage.record_call_use(kind, facts, spent, summary_thread, call_id)
                        else:
                            usage.record_call_end(call_id, kind, facts, outcome="empty", thread=summary_thread)
                        return resp, {}, []
                    raw_denied = body.get("denied_actions") or []
                    denied = raw_denied if isinstance(raw_denied, list) else [raw_denied]
                    err_text = str(body.get("error") or (f"denied actions: {denied}" if denied else ""))
                else:
                    err_text = str(body.get("error") or body.get("response") or "")
        if spent.fields().get("use"):
            usage.record_call_use(kind, facts, spent, summary_thread, call_id)
        err_text = (err_text or (result.stderr or "")).strip()
        sig = continuity.classify("antigravity", err_text) if err_text else {}
        if sig.get("kind") in ("limit", "quota"):
            if not spent.fields().get("use"):
                usage.record_call_end(call_id, kind, facts, outcome="limit", thread=summary_thread)
            return "", {"usage_limit": sig.get("when") or "unknown time", "error": "usage limit"}, []
        if not spent.fields().get("use"):
            usage.record_call_end(call_id, kind, facts, outcome="error", reason=err_text[:120], thread=summary_thread)
        if sig:
            return "", {"error": err_text[:300], "account": sig["kind"]}, []
        if err_text:
            return "", {"error": err_text[:300]}, denied
        if result.returncode:
            return "", {"error": f"exit {result.returncode}"}, []
        return "", {"error": "Antigravity gave no answer"}, []

    def ask(self, prompt: str, cwd: str, *, effort: str = "", summary_thread: str | None = None) -> tuple[str, dict[str, Any]]:
        """One print-mode turn without tool permissions (or scoped read-only inspection for decider)."""
        agy = config.agy_command()
        if not agy:
            return "", {"error": "agy not found"}
        if why := config.refused_exe(agy):
            return "", {"error": why}
        kind = "decider" if summary_thread in (None, "decider") else "summary"
        thread_ref = summary_thread or ""
        if kind == "decider":
            perms = decider_permissions(cwd)
            prefix = "Do not run shell commands or modify files; reply directly from the prompt (or read-only file inspection if needed).\n\n"
        else:
            perms = {"deny": list(PROMPT_ONLY_DENY_ACTIONS)}
            prefix = "Reply directly from the prompt text without calling any tools.\n\n"
        resp, info, denied = self._run_ask(agy, prompt, cwd, kind=kind, summary_thread=thread_ref, perms=perms, prefix=prefix)
        if resp or kind != "decider" or not denied:
            return resp, info
        # Headless agy auto-denies unmatched protected reads (e.g. out-of-workspace or secret paths) and aborts with
        # empty response. Retry once with every tool action explicitly denied so the model answers from the prompt.
        retry_prefix = (
            "A tool call was denied by read-only policy; do not call any tools and reply directly from the prompt text.\n\n"
        )
        retry_resp, retry_info, _ = self._run_ask(
            agy,
            prompt,
            cwd,
            kind=kind,
            summary_thread=thread_ref,
            perms={"deny": list(PROMPT_ONLY_DENY_ACTIONS)},
            prefix=retry_prefix,
        )
        if retry_resp or retry_info.get("usage_limit") or retry_info.get("account"):
            return retry_resp, retry_info
        return "", info if "denied actions" in str(info.get("error") or "") else retry_info

    DECIDER_PREFIX = ("Do not run shell commands or modify files; reply directly from the prompt (or read-only file "
                      "inspection if needed).\n\n")

    def invocation(self, spec: SessionSpec, host: Host) -> Invocation:
        """The standalone one-shot call (host.OneShotDriver): one headless agy stream-json turn with the decision
        engine's read-only permissions (scoped git metadata reads; commands, writes, network and MCP tools denied), the
        prompt as one user line on stdin. The program comes from the host, never from the board's settings. A spec with
        a session_id resumes that conversation."""
        exe = host.which("agy")
        if not exe:
            raise RuntimeError("agy (the Antigravity CLI) was not found on this PC")
        settings: dict[str, Any] = {"permissions": decider_permissions(spec.cwd)}
        if spec.cwd:
            settings["trustedWorkspaces"] = [spec.cwd]
        argv = [exe, "--input-format", "stream-json", "--output-format", "stream-json", "--disable-slash-commands",
                *(["--conversation", spec.session_id] if spec.session_id else []),
                *(["--model", spec.model] if spec.model else []),
                # agy's own model with its own effort, as Engine.ask runs it; a slug that ends in its effort takes none
                *(["--effort", EFFORT.get(spec.effort, "low")] if spec.model and not MODEL_EFFORT.search(spec.model) else []),
                "--settings", json.dumps(settings), "-p="]
        line = json.dumps({"event": "user", "message": {"content": self.DECIDER_PREFIX + spec.prompt}})
        return Invocation(argv, spec.cwd, stdin=line + "\n", timeout=spec.timeout)

    def reply(self, spec: SessionSpec, done: Completed) -> AskResult:
        """The reply from agy's stream-json result event: its response, or its error read as a usage limit or an
        account notice when it is one (denied actions say which)."""
        err_text = ""
        for raw in (done.stdout or "").splitlines():
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(ev, dict) or ev.get("event") != "result":
                continue
            body = ev.get("result")
            body = body if isinstance(body, dict) else {}
            if body.get("status", "SUCCESS") == "SUCCESS":
                resp = str(body.get("response") or "")
                if resp.strip():
                    return AskResult(resp, {})
                denied = body.get("denied_actions") or []
                denied = denied if isinstance(denied, list) else [denied]
                err_text = str(body.get("error") or (f"denied actions: {denied}" if denied else ""))
            else:
                err_text = str(body.get("error") or body.get("response") or "")
        err_text = (err_text or (done.stderr or "")).strip()
        sig = recognise.classify("antigravity", err_text) if err_text else {}
        if sig.get("kind") in ("limit", "quota"):
            return AskResult("", {"usage_limit": sig.get("when") or "unknown time", "error": "usage limit"})
        if sig:
            return AskResult("", {"error": err_text[:300], "account": sig["kind"]})
        if err_text:
            return AskResult("", {"error": err_text[:300]})
        if done.returncode:
            return AskResult("", {"error": f"exit {done.returncode}"})
        return AskResult("", {"error": "Antigravity gave no answer"})

    def transcript(self, sid: str | None) -> str:
        return transcript(sid)

    def handover(self, thread: dict[str, Any], tid: str = "") -> str:
        """First Antigravity run of a thread a Claude, Codex or Pi agent worked on."""
        return agents.takeover(tid, thread, "antigravity")

    def review_args(self, tid: str, t: dict[str, Any], run_id: str, run_dir: pathlib.Path | None = None) -> list[str]:
        """Use the normal hooked runner with plan mode enforced for independent reviews."""
        return args(tid, {**t, "mode": "plan"}, run_id, run_dir)

    def plan_run(self, ctx: RunContext) -> RunPlan:
        """agy driven by steer_runner.py (stream-json in and out), its conversation (agy_sid) resumed; every tool call
        passes the board's gate (pi_gate.py as agy's hook, from the run's own hook folder). agy takes no system prompt,
        so the board's rules (ctx.rules) go with each message, as for Codex."""
        tid, t, run_id = ctx.tid, ctx.thread, ctx.run_id
        text = ctx.rules
        if not t.get("agy_sid") and REGISTRY.has_history(t, self.caps.name):
            text += "\n\n" + self.handover(t, tid)       # a thread moved to Antigravity: where it stands
        text += MESSAGE_MARK + ctx.text
        rdir = ctx.run_dir()
        (rdir / "steer").mkdir(parents=True, exist_ok=True)
        argv = self.review_args(tid, t, run_id, rdir) if t.get("kind") == "review" else args(tid, t, run_id, rdir)
        # the hook folder is part of agy's workspace (--add-dir): without this its first file landed there (11 Dec)
        text += (f"\n\n(Your working folder is {t['cwd']}. The folder {argv[argv.index('--add-dir') + 1]} only holds "
                 "the board's check of your tool calls: never read or write anything there.)")
        cfg = {"engine": "antigravity", "argv": argv, "cwd": t["cwd"], "text": text,
               "steer_dir": str(rdir / "steer"), "stop_file": str(rdir / "stop")}
        (rdir / "run.json").write_text(json.dumps(cfg), encoding="utf-8")
        return RunPlan(ctx.runner_args(self.caps.runner, rdir / "run.json"), exe=argv[0],
                       env=agents.pi_gate(tid, run_id), runner_engine="antigravity",
                       steer_dir=cfg["steer_dir"], stop_file=cfg["stop_file"])


ENGINE = Antigravity()
