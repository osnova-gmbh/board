"""The contract between the board and an agent CLI (docs/engines.md, section 5). A driver builds a run; the board
starts, reads and ends it. A driver never starts a process, never writes the thread's state beyond what plan_run
says, and never decides whether a step is allowed: its gate asks the board's one command check."""
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from .caps import Capabilities
from .host import AskResult, Completed, Host, Invocation, LocalHost, OneShotDriver, SessionSpec, ask

__all__ = ["AskResult", "Completed", "Engine", "Host", "Invocation", "LocalHost", "OneShotDriver", "RunContext", "RunHost",
           "RunPlan", "SessionSpec", "ask", "board_host", "json_line", "kill_child_tree", "plan_session"]


@dataclass
class RunContext:
    """Everything a driver needs to plan one run. text is the message as the board composed it (the orchestrator's notes,
    the opening, the skill links); a driver adds only what is its own: a hand-over, the board's rules when the engine has
    no system prompt, a note about its hook folder."""
    tid: str
    thread: dict[str, Any]
    message: dict[str, Any]
    run_id: str
    text: str
    rules: str = ""          # the board's rules, for an engine that has no system prompt (runs.rules_in_message)
    host: "Host | None" = None          # who runs the plan: its run folders, its runners, its refused programs
                                        # (None: the board's own, board_host())
    spec: "SessionSpec | None" = None   # the call as a standalone caller described it (plan_session), when there is one

    def on(self) -> "Host":
        """The host this run is planned for."""
        return self.host if self.host is not None else board_host()

    def _run_host(self) -> "RunHost":
        """The host that keeps run folders and runners: the board's own when none is set; a host that cannot is an error."""
        if self.host is None:
            return BoardHost()
        if not isinstance(self.host, RunHost):
            raise TypeError(f"{type(self.host).__name__} keeps no run folders or runners (not a RunHost)")
        return self.host

    def run_dir(self) -> pathlib.Path:
        """The run's own folder (run.json, steer/, stop), from the host when it keeps run folders, else the board's."""
        host = self._run_host()
        return pathlib.Path(host.run_dir(self.tid, self.run_id))

    def runner_args(self, runner: str, run_json: pathlib.Path) -> list[str]:
        """The command line that starts a runner program on its run.json: the host's interpreter and runner folder."""
        own = self._run_host()
        return [own.python(), "-I", own.runner(runner), str(run_json)]

    def refused(self, exe: str) -> str:
        """Why the host won't start this program ('' when it may)."""
        return self.on().refused(exe)


@dataclass
class RunPlan:
    """What the board starts: `args` is the command line of the process it spawns (a runner program, or the CLI itself);
    env is added to the agent's environment; the rest is what the thread records for a steerable run."""
    args: list[str]
    exe: str = ""                                     # the agent program the runner starts, checked before it does
                                                      # ('' for Claude: the board's own config.CLAUDE, read by runs.start_run)
    env: dict[str, str] = field(default_factory=dict)
    runner_engine: str = ""                           # '' when the run can't take a message while it works
    steer_dir: str = ""
    stop_file: str = ""
    prompt: str | None = None                         # what goes on the agent's stdin (a plain run: Claude's probe)
    codex_config: dict[str, Any] | None = None        # trusted launch inputs for the board-side hook probe
    planned: bool = False                             # an "Opus plans, Sonnet executes" thread's planning run


class Engine(Protocol):
    """One agent CLI. Only the parts that have been moved behind the interface are required of a driver; the rest of the
    contract is in docs/engines.md and grows with each engine that is moved."""
    caps: Capabilities

    def missing(self) -> str:
        """Why this PC can't run it ('' when it can)."""

    def plan_run(self, ctx: RunContext) -> RunPlan:
        """The run for this message, resumed when the thread has a session. May set the thread's session id. Raises
        RuntimeError (with the reason) when it can't be started."""

    def handover(self, thread: dict[str, Any], tid: str = "") -> str:
        """Where the work stands, for a thread another engine worked on until now."""

    def ask(self, prompt: str, cwd: str, *, effort: str = "low", model: str = "") -> tuple[str, dict[str, Any]]:
        """The read-only one-shot call (the decision engine, reviews, summaries): (reply, info). A driver that keeps to
        host.OneShotDriver gets this from host.ask(driver, SessionSpec(...), board_host()).pair()."""


@runtime_checkable
class RunHost(Host, Protocol):
    """A host that also starts the board's steerable runs: where a run's folder is and which runner programs it has. A
    driver's plan_run asks these through RunContext (run_dir, runner_args), never board.config directly."""

    def run_dir(self, tid: str, run_id: str) -> pathlib.Path:
        """The folder of one run (created by the driver when it writes run.json)."""

    def runner(self, name: str) -> str:
        """The full path of a runner program (steer_runner.py, codex_runner.py, ...)."""

    def python(self) -> str:
        """The interpreter that starts a runner."""


class BoardHost(LocalHost):
    """The board's host for standalone drivers: its refused programs and its clean environment (board/config.py), read
    when a call is made, so importing base.py never loads the board's settings."""

    def which(self, program: str) -> str:
        return shutil.which(program) or ""

    def refused(self, exe: str) -> str:
        from .. import config      # (here: config reads the board's settings when imported)
        return config.refused_exe(exe)

    def environment(self) -> dict[str, str]:
        from .. import config
        return config.clean_env(strip_session=True)

    def run_dir(self, tid: str, run_id: str) -> pathlib.Path:
        from .. import config
        return config.DATA / "runs" / f"{tid}-{run_id}"

    def runner(self, name: str) -> str:
        from .. import config
        return str(config.RUNNERS / name)

    def python(self) -> str:
        return sys.executable


def board_host() -> Host:
    """The host a board module passes to host.ask(): a driver called through it runs exactly as the board starts CLIs."""
    return BoardHost()


def plan_session(driver: Any, spec: SessionSpec, host: Host | None = None, *, tid: str, run_id: str,
                 thread: dict[str, Any] | None = None, message: dict[str, Any] | None = None, text: str | None = None,
                 rules: str = "") -> tuple[RunPlan, dict[str, Any]]:
    """A driver's run for a standalone caller: what to run (spec) and who runs it (host) in; the RunPlan and the thread
    it was planned on out. That thread is a copy of `thread` with the spec on it: its folder, model, effort, plan mode
    when read-only, and spec.session_id as the engine's conversation id; a driver that starts a conversation (Pi, the
    fixture agent) leaves its new id there. spec.env goes under the plan's own env."""
    t = dict(thread or {})
    t["cwd"] = spec.cwd
    if spec.model:
        t["model"] = spec.model
    if spec.effort:
        t["effort"] = spec.effort
    if spec.read_only:
        t["mode"] = "plan"
    sid_field = getattr(getattr(driver, "caps", None), "sid_field", "")
    if spec.session_id and sid_field:
        t[sid_field] = spec.session_id
    body = spec.prompt if text is None else text
    msg = dict(message or {"id": run_id, "text": spec.prompt})
    plan: RunPlan = driver.plan_run(RunContext(tid, t, msg, run_id, body, rules=rules, host=host, spec=spec))
    if spec.env:
        plan.env = {**spec.env, **plan.env}
    return plan, t


def json_line(value: Any) -> str:
    """Keep Unicode legible and replace isolated UTF-16 code units before writing UTF-8."""
    return json.dumps(value, ensure_ascii=False).encode("utf-8", "replace").decode()


def kill_child_tree(child: Any) -> None:
    """Runner children own a POSIX session. Windows runners also inherit the board's job."""
    try:
        if sys.platform != "win32":
            os.killpg(child.pid, signal.SIGKILL)
            return
        if child.poll() is not None:
            return
        if subprocess.run(["taskkill", "/PID", str(child.pid), "/T", "/F"], capture_output=True,
                          timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).returncode == 0:
            return
    except (OSError, subprocess.TimeoutExpired):
        pass
    if child.poll() is None:
        try:
            child.kill()
        except OSError:
            pass
