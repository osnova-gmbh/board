"""The contract between the board and an agent CLI (docs/engines.md, section 5). A driver builds a run; the board
starts, reads and ends it. A driver never starts a process, never writes the thread's state beyond what plan_run
says, and never decides whether a step is allowed: its gate asks the board's one command check.

The contract itself lives in agent_engines.base and agent_engines.host (the agent-engines package, docs/engines.md
section 9) and is re-exported here. What stays here is the board's own host: BoardHost (its refused programs, its clean
environment, its run folders and runners, read from board/config.py when a call is made, so importing this module never
loads the board's settings), and RunContext and plan_session, which default to that host when none is given."""
import pathlib
import shutil
import sys
from typing import Any

from agent_engines.base import (
    Engine as Engine,
    RunContext as _RunContext,
    RunHost as RunHost,
    RunPlan as RunPlan,
    json_line as json_line,
    kill_child_tree as kill_child_tree,
    plan_session as _plan_session,
)

from .host import AskResult, Completed, Host, Invocation, LocalHost, OneShotDriver, SessionSpec, ask

__all__ = ["AskResult", "BoardHost", "Completed", "Engine", "Host", "Invocation", "LocalHost", "OneShotDriver",
           "RunContext", "RunHost", "RunPlan", "SessionSpec", "ask", "board_host", "json_line", "kill_child_tree",
           "plan_session"]


class BoardHost(LocalHost):
    """The board's host for standalone drivers: its refused programs and its clean environment (board/config.py), read
    when a call is made, so importing base.py never loads the board's settings."""

    def which(self, program: str) -> str:
        return shutil.which(program) or ""

    def refused(self, exe: str) -> str:
        from ..core import config      # (here: config reads the board's settings when imported)
        return config.refused_exe(exe)

    def environment(self) -> dict[str, str]:
        from ..core import config
        return config.clean_env(strip_session=True)

    def run_dir(self, tid: str, run_id: str) -> pathlib.Path:
        from ..core import config
        return config.DATA / "runs" / f"{tid}-{run_id}"

    def runner(self, name: str) -> str:
        from ..core import config
        return str(config.RUNNERS / name)

    def python(self) -> str:
        return sys.executable


def board_host() -> Host:
    """The host a board module passes to host.ask(): a driver called through it runs exactly as the board starts CLIs."""
    return BoardHost()


class RunContext(_RunContext):
    """agent_engines.base.RunContext planned on the board's own host when none is given (host=None): its run folders
    under config.DATA, its runners, its refused programs. A host that keeps no run folders is still an error."""

    def on(self) -> Host:
        """The host this run is planned for."""
        return self.host if self.host is not None else board_host()

    def _run_host(self) -> RunHost:
        """The host that keeps run folders and runners: the board's own when none is set; a host that cannot is an error."""
        if self.host is None:
            return BoardHost()
        return super()._run_host()


def plan_session(driver: Any, spec: SessionSpec, host: Host | None = None, *, tid: str, run_id: str,
                 thread: dict[str, Any] | None = None, message: dict[str, Any] | None = None, text: str | None = None,
                 rules: str = "") -> tuple[RunPlan, dict[str, Any]]:
    """agent_engines.base.plan_session on the board's own host when none is given (see its doc)."""
    return _plan_session(driver, spec, host if host is not None else board_host(), tid=tid, run_id=run_id,
                         thread=thread, message=message, text=text, rules=rules)
