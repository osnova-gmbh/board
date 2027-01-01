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
    deep_link: NotRequired[str]     # a route of the page (board/deeplinks.py): the button opens it and sends nothing


class Spawn(TypedDict):
    title: str
    folder: str
    question: str
    evidence: str


class Decision(TypedDict, total=False):
    """parse_decision(): one engine reply."""
    decision: str                   # continue | review | ask-user | complete | park | pause | spawn
    reason: str
    message: str
    review: str
    ask_user: str
    waits_for: str                  # for park: what the thread waits for, in one line
    put_off: str                    # for park: the user's own words that put the rest off, or "outside" (PUT OFF:)
    ground: dict[str, str]          # set by the board: why the park stands ({"on": you | outside | report, "why": ...})
    unparked: bool                  # set by the board: it sent the agent on where the engine parked without a ground
    importance: str                 # a level from board-settings.json (now | soon | digest)
    classes: str                    # the policy classes the decision is about, as the engine wrote them (CLASS:)
    user_said: str                  # "<classes> | <the user's own words>": a yes the user already gave (USER SAID:)
    options: list[Option]
    notify: list[tuple[str, str]]
    spawn: Spawn
    blocked: str                    # set by the board: the step the user-only filter held back from a continue
    asked: list[str]                # set by the board: the policy classes a held step's question is about
    held_step: dict[str, Any]       # set by the board: the held step a question asks (step, its cards' commands)
