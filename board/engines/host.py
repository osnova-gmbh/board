"""The standalone side of the engine contract (docs/engines.md, section 5): what a driver needs from whoever runs it, and
the one-shot ask() that drives a read-only call through it. Pure: it imports nothing from the board, so a driver written
against Host and SessionSpec runs in any program, a test or another tool, without board.store or board.config.

A one-shot call has three parts. The caller says what it wants (SessionSpec). The driver turns that into one process
(Invocation) and reads the process back (AskResult): it never starts the process itself. The host starts it, says which
programs it refuses, gives the environment and keeps the cost (Host). LocalHost is the plain default: PATH, os.environ
and subprocess. The board's own host, with its refused programs and its clean environment, is base.board_host()."""
from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from .caps import Capabilities

# environment variables that mark a parent agent session: a child CLI that sees them thinks it is nested inside one
PARENT_SESSION_ENV = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED")


@dataclass(frozen=True)
class SessionSpec:
    """One call the caller wants: the prompt, where it runs, and how. read_only is the default: a one-shot call is the
    board's own question (a decision, a review, a summary), never work on the repository."""
    prompt: str
    cwd: str
    model: str = ""
    effort: str = "low"
    read_only: bool = True
    timeout: float = 600.0
    session_id: str = ""                                  # resume this conversation ('' for a fresh one)
    env: Mapping[str, str] = field(default_factory=dict)  # added to the host's environment for this call only


@dataclass
class Invocation:
    """The one process a driver asks the host to start for a spec. stdin carries the prompt where the CLI takes it."""
    argv: list[str]
    cwd: str
    stdin: str | None = None
    env: dict[str, str] = field(default_factory=dict)     # added on top of Host.environment()
    timeout: float = 600.0


@dataclass
class Completed:
    """What the host saw of the process."""
    returncode: int
    stdout: str
    stderr: str = ""
    secs: float = 0.0
    timed_out: bool = False


@dataclass
class AskResult:
    """The reply and what is known about the call: cost_usd, error, usage_limit, account, secs (the keys the decision
    engine reads from Engine.ask's info today)."""
    text: str
    info: dict[str, Any] = field(default_factory=dict)

    def pair(self) -> tuple[str, dict[str, Any]]:
        """As Engine.ask returns it: (text, info)."""
        return self.text, self.info


@runtime_checkable
class Host(Protocol):
    """What a driver may ask of the program that runs it. Nothing else: no thread, no store, no settings file."""

    def which(self, program: str) -> str:
        """The full path of an agent program ('' when it isn't installed)."""

    def refused(self, exe: str) -> str:
        """Why this program won't be started ('' when it may)."""

    def environment(self) -> dict[str, str]:
        """The environment a child CLI starts with (a fresh copy each call)."""

    def execute(self, inv: Invocation) -> Completed:
        """Start the process, wait for it (at most inv.timeout) and return what it printed."""

    def record(self, engine: str, spec: SessionSpec, result: AskResult) -> None:
        """Keep the call's facts (its cost, its model): the board's ledger, a list in a test, or nothing."""


@runtime_checkable
class OneShotDriver(Protocol):
    """The one-shot side of an engine driver: build the process for a spec, read the process back."""
    caps: Capabilities

    def invocation(self, spec: SessionSpec, host: Host) -> Invocation:
        """The process for this spec. Raises RuntimeError (with the reason) when it can't be built."""

    def reply(self, spec: SessionSpec, done: Completed) -> AskResult:
        """The reply and its facts from what the process printed."""


class LocalHost:
    """The default host: PATH, this process's environment without parent-session markers, subprocess. It refuses .cmd and
    .bat programs (cmd.exe would read the prompt as commands), as the board does. calls keeps what record() was given."""

    def __init__(self, env: Mapping[str, str] | None = None) -> None:
        self._env = dict(os.environ if env is None else env)
        self.calls: list[tuple[str, SessionSpec, AskResult]] = []

    def which(self, program: str) -> str:
        return shutil.which(program, path=self._env.get("PATH")) or ""

    def refused(self, exe: str) -> str:
        if pathlib.Path(str(exe or "")).suffix.lower() in (".cmd", ".bat"):
            return f"{exe} is a .cmd/.bat script, which won't be started (cmd.exe would read the prompt as commands)"
        return ""

    def environment(self) -> dict[str, str]:
        env = dict(self._env)
        for key in PARENT_SESSION_ENV:
            env.pop(key, None)
        return env

    def execute(self, inv: Invocation) -> Completed:
        return run_process(inv, {**self.environment(), **inv.env})

    def record(self, engine: str, spec: SessionSpec, result: AskResult) -> None:
        self.calls.append((engine, spec, result))


def run_process(inv: Invocation, env: dict[str, str]) -> Completed:
    """Start inv with env, feed it stdin, wait at most inv.timeout. A timeout kills the process and is reported, not
    raised; a program that can't be started raises OSError."""
    t0 = time.monotonic()
    try:
        p = subprocess.run(inv.argv, cwd=inv.cwd or None, input=inv.stdin, env=env, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=inv.timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        err = e.stderr.decode("utf-8", "replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
        return Completed(-1, out, err, round(time.monotonic() - t0, 3), timed_out=True)
    return Completed(p.returncode, p.stdout or "", p.stderr or "", round(time.monotonic() - t0, 3))


def ask(driver: OneShotDriver, spec: SessionSpec, host: Host | None = None) -> AskResult:
    """One read-only call through a driver: build the process, check the program, run it, read it, record it. Every
    failure comes back as info["error"], never as an exception, as Engine.ask's callers expect."""
    host = LocalHost() if host is None else host
    name = driver.caps.name
    t0 = time.monotonic()
    if spec.read_only and not driver.caps.read_only:
        return AskResult("", {"error": f"{name} can't run read-only", "secs": 0.0})
    try:
        inv = driver.invocation(spec, host)
    except RuntimeError as e:
        return AskResult("", {"error": str(e)[:300], "secs": 0.0})
    exe = inv.argv[0] if inv.argv else ""
    why = "no program to start" if not exe else host.refused(exe)
    if why:
        return AskResult("", {"error": why, "secs": 0.0})
    if spec.env:
        inv.env = {**spec.env, **inv.env}
    try:
        done = host.execute(inv)
    except OSError as e:
        return AskResult("", {"error": f"{name} could not start: {e}"[:300], "secs": round(time.monotonic() - t0, 3)})
    if done.timed_out:
        result = AskResult("", {"error": f"{name} timed out after {inv.timeout:g}s", "secs": done.secs})
    else:
        result = driver.reply(spec, done)
        result.info.setdefault("secs", done.secs)
        if done.returncode and not result.text and "error" not in result.info:
            result.info["error"] = (done.stderr.strip() or f"{name} exited {done.returncode}")[:300]
    host.record(name, spec, result)
    return result
