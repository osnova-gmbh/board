"""Who made a decision or a change. Every decision and every change the board records says which of these six did it,
in the field "actor" (the decisions log, messages, cards, holds, waits, start conditions, discards, accepted reviews,
repository rules, go-aheads, the last decision of a thread), and the page shows it in these words:

  user          the user, on the page or in their own words
  orchestrator  the orchestrator, its main run or its intake run, when it acts through the board's routes
  engine        the decision engine: the model the board asks for each finished run
  agent         a thread's own agent (or a probe's)
  reviewer      an independent review thread
  rule          the board's own rules: timers, brakes, checks, restarts, the usage limit

The older fields stay as they were (a log line's "source", a card's "by", a hold's "by"): this one never replaces them,
it says in one vocabulary what they said in several. A record that carries none is read through of_source /
of_decision, so the page and the log are complete for old records too."""
from typing import Any

USER, ORCHESTRATOR, ENGINE, AGENT, REVIEWER, RULE = "user", "orchestrator", "engine", "agent", "reviewer", "rule"
ALL = (USER, ORCHESTRATOR, ENGINE, AGENT, REVIEWER, RULE)

LABEL = {USER: "you", ORCHESTRATOR: "the orchestrator", ENGINE: "the decision engine", AGENT: "the thread's agent",
         REVIEWER: "a reviewer", RULE: "a board rule"}

# what the older fields said, as an actor. "source" of a log line, "by" of a hold or a wait, "added_by" of a rule.
_SOURCE = {"user": USER, "you": USER, "orchestrator": ORCHESTRATOR, "model": ORCHESTRATOR, "engine": ENGINE, "summary": ENGINE,
           "agent": AGENT, "probe": AGENT, "reviewer": REVIEWER, "review": REVIEWER}
# a card's "by" (the reason it was decided that way): none of these names a person, except an orchestrator's or the engine's
_CARD = {"policy": RULE, "rule": RULE, "merge check": RULE, "your no": RULE, "no answer": RULE, "one at a time": RULE,
         "user-words": RULE}


def of_source(source: object) -> str:
    """The actor an older "source" / "by" value stands for (the board's own rules when it names none or an unknown one)."""
    s = str(source or "").strip().lower()
    if s in ALL:
        return s
    if s.startswith("the user"):                 # "the user", and "the user, via the orchestrator" (recorded before 13 Dec)
        return ORCHESTRATOR if "via the orchestrator" in s else USER
    return _SOURCE.get(s, RULE)


def of_decision(entry: dict[str, Any]) -> str:
    """The actor of one decisions-log entry: the one it names, else by its "source", else by its kind (a review's
    result comes from the reviewer, the engine's own decisions from the engine), else the board's rules."""
    named = entry.get("actor")
    if named in ALL:
        return str(named)
    if entry.get("source"):
        return of_source(entry["source"])
    kind = str(entry.get("decision") or "")
    if kind.startswith("review-") and kind != "review-round":
        return REVIEWER
    if kind in ("continue", "review", "ask-user", "complete", "park", "pause", "spawn", "notify"):
        return ENGINE
    return RULE


def of_card(card: dict[str, Any]) -> str:
    """Who decided a permission card: the actor it records; else by what it says (the user's click leaves no "by")."""
    named = card.get("decidedBy")
    if named in ALL:
        return str(named)
    by = str(card.get("by") or "").strip().lower()
    if by in _CARD:
        return _CARD[by]
    if by == "orchestrator":           # the engine answers for the orchestrator and marks its cards auto; the orchestrator's run does not
        return ENGINE if card.get("auto") else ORCHESTRATOR
    if by == "user":
        return USER
    return USER if card.get("state") in ("allowed", "denied") and not card.get("auto") else RULE


def of_message(m: dict[str, Any]) -> str:
    """Who wrote a message: the actor it records; else by its flags."""
    named = m.get("actor")
    if named in ALL:
        return str(named)
    if m.get("review"):
        return REVIEWER
    if m.get("from_orch"):
        return ORCHESTRATOR
    if m.get("from_agent"):
        return AGENT
    if m.get("by_orch"):
        return {"continue": ENGINE, "review": ENGINE, "notify": ENGINE}.get(str(m.get("orch_kind") or ""), RULE)
    if m.get("auto") or m.get("event"):
        return RULE
    return USER


def label(actor: object) -> str:
    return LABEL.get(str(actor), LABEL[RULE])


def stamp(d: dict[str, Any], actor: str | None = None) -> dict[str, Any]:
    """Put the actor on a record (kept when it has one): returns the record."""
    if d.get("actor") not in ALL:
        d["actor"] = actor if actor in ALL else of_decision(d)
    return d
