"""Shapes the board works with: the plain dicts in state.json, and the typed parts of an engine reply."""
from typing import Any, NotRequired, TypedDict

# Shapes the engine works with. state.json holds plain dicts; these name the fields the engine relies on.
Thread = dict[str, Any]          # a board thread (id, title, goal, cwd, status, options, kind, spawned_by, ...)
Message = dict[str, Any]         # a board message (id, thread, text, at, state, answer, cost, by_orch, review, ...)
Summary = dict[str, Any]         # parse_summary(): done, left, needs, goal_reached, checkpoint, result, evidence, ...


class Option(TypedDict):
    label: str
    text: str
    rec: NotRequired[bool]
    review: NotRequired[str]


class Spawn(TypedDict):
    title: str
    folder: str
    question: str
    evidence: str


class Decision(TypedDict, total=False):
    """parse_decision(): one engine reply."""
    decision: str                   # continue | review | ask-user | complete | pause | spawn
    reason: str
    message: str
    review: str
    ask_user: str
    importance: str                 # a level from board-settings.json (now | soon | digest)
    options: list[Option]
    notify: list[tuple[str, str]]
    spawn: Spawn
    blocked: str                    # set by the board: the step the user-only filter held back from a continue
