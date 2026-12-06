"""The decision engine's brakes: spend, decisions and automatic continues per thread, and the no-progress rule."""
from typing import Any
from . import policy, store, textrules
from .shapes import Message

ENGINE_KINDS = ("continue", "review", "ask-user", "complete", "park", "pause", "spawn")
LEGACY_KINDS = {"approve": "continue", "answer": "continue", "escalate": "ask-user", "ask": "ask-user",
                "ask_user": "ask-user", "askuser": "ask-user", "done": "complete", "stop": "pause", "paused": "pause",
                "parked": "park"}
COUNTED = set(ENGINE_KINDS) | {"approve", "answer", "escalate"}     # what the per-hour brake counts


def norm_kind(raw: str | None) -> str:
    w = (raw or "").strip().strip("*`<>[] ").lower().split()
    k = w[0].rstrip(".,:;|") if w else ""
    if k == "ask" and len(w) > 1 and w[1].startswith("user"):
        k = "ask-user"
    k = LEGACY_KINDS.get(k, k)
    return k if k in ENGINE_KINDS else ""


def engine_spend(tid: str, decs: list[dict[str, Any]], now_s: float) -> float:
    """What the decision engine itself cost for this thread in the last hour: every logged call with a cost (decisions,
    failed tries, Claude fallbacks). Each engine call is a fresh session, so its total_cost_usd is its own; an entry
    marked cost_dup repeats a fallback's cost and isn't counted twice."""
    return round(sum(float(d.get("cost_usd") or 0) for d in decs
                     if d.get("thread") == tid and not d.get("cost_dup") and store.ts(d.get("at")) >= now_s - 3600), 4)


SAME_SESSION = 0.05        # a total at most this share under the one before it is still the same session


def own_spend(tid: str, msgs: list[Message]) -> list[tuple[Message, float]]:
    """(the answer's message, what that answer itself cost) for every answer of the thread that reports a cost, in the
    order the answers came. A resumed Claude session reports its whole running total as total_cost_usd, so an answer's own
    spend is the increase over the total before it. The order is the answers', not the messages': a message sent
    while the thread works can be answered before an earlier one. A much lower total is a fresh session, which
    counts in full. A total that is only a little lower is the same session, and never counts in full: two of its
    runs overlapped, and the second started from the total before the first (5 Dec: a session at $176.11 reported
    $175.94 next; that whole total was booked as one hour's spend, and the thread was paused for $184 against a $40
    cap after spending $8)."""
    answers = sorted((m for m in msgs if m["thread"] == tid and m.get("cost") is not None),
                     key=lambda m: store.ts(m.get("answeredAt")))
    out: list[tuple[Message, float]] = []
    prev = 0.0
    for m in answers:
        c = float(m["cost"])
        fresh = c < prev * (1 - SAME_SESSION)
        out.append((m, c if fresh else max(0.0, c - prev)))
        prev = c
    return out


def run_cost(tid: str, msgs: list[Message], msg: Message) -> float | None:
    """What this answer's run itself cost, or None when it reports no cost: never its session's running total. The
    decision engine is told this figure, and "rising cost with nothing new" is one of its grounds to pause."""
    return next((round(own, 4) for m, own in own_spend(tid, msgs) if m is msg or (m.get("id") and m.get("id") == msg.get("id"))), None)


def spend_last_hour(tid: str, msgs: list[Message], now_s: float, decs: list[dict[str, Any]] | None = None) -> float:
    """The thread's spend in the last hour: its own runs (own_spend), plus (given its logged decisions) the decision
    engine's calls."""
    spent = engine_spend(tid, decs, now_s) if decs else 0.0
    return round(spent + sum(own for m, own in own_spend(tid, msgs) if store.ts(m.get("answeredAt")) >= now_s - 3600), 4)


def user_spoke_at(tid: str, msgs: list[Message]) -> str:
    """When the user last wrote to the thread. Buttons count; the engine's, the board's and other agents' messages
    (sent without the page's token, marked from_agent) don't: an agent can't reset the user's brakes."""
    return max((m["at"] for m in msgs if m["thread"] == tid and not m.get("by_orch") and not m.get("auto")
                and not m.get("from_agent") and m.get("state") != "deleted"), default="")


def brakes(tid: str, msgs: list[Message], decs: list[dict[str, Any]], now_s: float) -> tuple[str, str] | None:
    """Checked before every engine run. Returns (decision, reason) when a brake hits, else None.
    decs: this thread's logged decisions (oldest first)."""
    spent = spend_last_hour(tid, msgs, now_s, decs)          # runs AND the engine's own decision calls
    cap = policy.limit("agent_cost_per_hour")
    if spent > cap:
        return ("pause", f"budget: ${spent:.2f} spent in the last hour, over the ${cap:.2f} cap for one thread")
    hour = [d for d in decs if d.get("decision") in COUNTED and not d.get("brake") and store.ts(d.get("at")) >= now_s - 3600]
    per_hour = int(policy.limit("decisions_per_hour"))
    if len(hour) >= per_hour:
        return ("ask-user", f"brake: {len(hour)} engine decisions in the last hour (limit {per_hour})")
    since = user_spoke_at(tid, msgs)
    streak = sum(1 for d in decs if d.get("decision") in ("continue", "approve", "answer") and not d.get("brake")
                 and (d.get("at") or "") >= since)
    in_a_row = int(policy.limit("continues_without_you"))
    if streak >= in_a_row:
        return ("ask-user", f"brake: {streak} automatic continues since you last wrote (limit {in_a_row})")
    return None


def answered_runs(tid: str, msgs: list[Message]) -> list[Message]:
    return [m for m in msgs if m["thread"] == tid and m.get("state") == "answered" and not m.get("review") and m.get("answer")]


def stalled(tid: str, msgs: list[Message]) -> str:
    """No real progress: the last two answers of engine-driven runs carry the same DONE line."""
    runs = answered_runs(tid, msgs)[-2:]
    if len(runs) < 2 or not runs[-1].get("by_orch"):
        return ""
    dones = [" ".join((textrules.parse_summary(m["answer"]).get("done") or "").lower().split()) for m in runs]
    if dones[0] and dones[0] == dones[1]:
        return f"no progress: the same DONE twice in a row (\"{textrules.short(dones[0], 70)}\")"
    return ""
