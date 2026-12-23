"""What each agent CLI can do, in one table. Nothing outside board/engines/ keeps a list of engines of its own: it asks
this table (caps_of("pi").paid, not `engine in ("pi", "antigravity")`). Pure data: it imports nothing from the board, so
every module may import it."""
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Capabilities:
    name: str
    sid_field: str            # the thread field that holds the engine's own conversation id ('' when it has none)
    account: str              # the account it spends: a cloud session spends the Claude account
    runner: str               # the program that drives its steerable runs ('' when its runs can't take input)
    work: bool                # a work thread may run on it
    own_runs: bool            # the board's own runs (decider, reviews, summaries, orchestrator) may run on it
    steerable: bool           # takes a message while it works
    read_only: bool           # can run a plan-mode thread or a probe without write access
    compact: bool             # has its own compaction
    paid: bool                # billed per token: it gets the user's cost caps
    review: bool              # an independent review may run on it
    system_prompt: bool       # takes the board's rules as a system prompt (else they go inside the message)
    native_skills: bool       # takes skills as inputs (else the board writes a link text)
    synthetic: bool = False   # replay/benchmark engine; opt-in only, excluded from default production lists


CLAUDE, CODEX, PI, ANTIGRAVITY, CLOUD, FIXTURE = "claude", "codex", "pi", "antigravity", "cloud", "fixture-agent"      # the names callers use (engines.CLAUDE), so no caller spells one
AGY = "agy"                                                       # the Antigravity CLI's program name (a process to recognise, not an engine id)


CAPS: dict[str, Capabilities] = {c.name: c for c in (
    Capabilities("claude", "ccid", "claude", "steer_runner.py", work=True, own_runs=True, steerable=True, read_only=True,
                 compact=True, paid=False, review=True, system_prompt=True, native_skills=False),
    Capabilities("codex", "codex_sid", "codex", "codex_runner.py", work=True, own_runs=True, steerable=True, read_only=True,
                 compact=True, paid=False, review=True, system_prompt=False, native_skills=True),
    Capabilities("pi", "pi_sid", "pi", "steer_runner.py", work=True, own_runs=False, steerable=True, read_only=True,
                 compact=True, paid=True, review=True, system_prompt=True, native_skills=False),
    Capabilities("antigravity", "agy_sid", "antigravity", "steer_runner.py", work=True, own_runs=True, steerable=True,
                 read_only=True, compact=False, paid=False, review=True, system_prompt=False, native_skills=False),
    # a Claude Code session on claude.ai: no engine to pick for a thread (a thread is moved there), no steering
    Capabilities("cloud", "", "claude", "cloud_runner.py", work=False, own_runs=False, steerable=False, read_only=False,
                 compact=False, paid=False, review=False, system_prompt=False, native_skills=False),
    # zero-cost replay & chaos benchmark CLI (fixture_agent.py): opt-in via BOARD_FIXTURE_AGENT=1 or settings
    Capabilities("fixture-agent", "fixture_sid", "fixture-agent", "steer_runner.py", work=True, own_runs=True, steerable=True,
                 read_only=True, compact=False, paid=False, review=False, system_prompt=False, native_skills=False, synthetic=True),
)}


def caps_of(engine: str) -> Capabilities:
    """The capabilities of an engine; KeyError for a name the board doesn't know."""
    return CAPS[engine]


def names(*, include_synthetic: bool = False, **want: bool) -> tuple[str, ...]:
    """The engines (in the table's order) whose capabilities match, e.g. names(work=True, paid=True).
    Synthetic benchmark engines are excluded unless include_synthetic=True or synthetic=... is passed."""
    if not include_synthetic and "synthetic" not in want:
        want = {**want, "synthetic": False}
    return tuple(n for n, c in CAPS.items() if all(getattr(c, k) == v for k, v in want.items()))


def sid_fields(*, include_synthetic: bool = False) -> dict[str, str]:
    """engine -> the thread field that holds its conversation id, for the engines a thread can run on."""
    return {n: c.sid_field for n, c in CAPS.items() if c.work and (include_synthetic or not c.synthetic)}


def engine_of(t: dict[str, Any]) -> str:
    """The engine a thread's local runs use: its own `engine` when that is a known work engine, else Claude."""
    e = t.get("engine")
    return e if e in CAPS and CAPS[e].work and e != "claude" else "claude"
