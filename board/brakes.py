"""The decision engine's brakes: spend, decisions and automatic continues per thread, and the no-progress rule."""
from typing import Any
from . import config, policy, store, textrules
from .shapes import Message

ENGINE_KINDS = ("continue", "review", "ask-user", "complete", "park", "pause", "spawn")
LEGACY_KINDS = {"approve": "continue", "answer": "continue", "escalate": "ask-user", "ask": "ask-user",
                "ask_user": "ask-user", "askuser": "ask-user", "done": "complete", "stop": "pause", "paused": "pause",
                "parked": "park"}
COUNTED = set(ENGINE_KINDS) | {"approve", "answer", "escalate"}     # what the per-hour brake counts


def norm_kind(raw: str | None) -> str:
    k = " ".join((raw or "").strip("*`<>[] .,:;\t\n").lower().split())
    if k == "ask user":
        k = "ask-user"
    k = LEGACY_KINDS.get(k, k)
    return k if k in ENGINE_KINDS else ""


def call_cost(d: dict[str, Any]) -> float:
    """What the one engine call a logged entry stands for cost. Every engine call is a fresh session, so its
    total_cost_usd is its own. An entry whose call was already booked by another one (a decision taken from an
    engine-fallback reply) carries no cost_usd; older lines marked such a repeat cost_dup instead."""
    c = d.get("cost_usd")
    return 0.0 if d.get("cost_dup") or not isinstance(c, (int, float)) else float(c)


def cost_fields(info: dict[str, Any]) -> dict[str, Any]:
    """The cost of one engine call for its log entry: cost_usd once per call, never a sum that keeps growing, and
    nothing when the entry that made the call already booked it."""
    if info.get("cost_logged"):
        return {"cost_in": "engine-fallback"}
    c = info.get("cost_usd")
    return {"cost_usd": round(float(c), 6)} if isinstance(c, (int, float)) else {}


def engine_spend(tid: str, decs: list[dict[str, Any]], now_s: float) -> float:
    """What the decision engine itself cost for this thread in the last hour: every logged call with a cost (decisions,
    failed tries, Claude fallbacks), each once (call_cost)."""
    return round(sum(call_cost(d) for d in decs if d.get("thread") == tid and store.ts(d.get("at")) >= now_s - 3600), 4)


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
    """When the user last wrote to the thread. Only typed messages count. The engine's, the board's and other agents' messages
    (sent without the page's token, marked from_agent) don't: an agent can't reset the user's brakes."""
    return store.last_user_message(tid, msgs).get("at", "")


def after_user(d: dict[str, Any], user: Message) -> bool:
    """Break ties by message identity. Backdated runs cannot reset a later brake."""
    stamp, since = d.get("at") or "", user.get("at") or ""
    if stamp == since and "userMessageId" in d:
        return bool(d["userMessageId"] == user.get("id"))
    return stamp >= since


def is_continue_brake(reason: str | None) -> bool:
    """True when a brake reason is the automatic continue-streak brake (e.g. 10 continues in a row)."""
    low = str(reason or "").lower()
    return "continues" in low and ("brake" in low or "in a row" in low or "without you" in low)


def streak_decisions(tid: str, msgs: list[Message], decs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The automatic continues that count toward the streak brake: those logged after the user last wrote and after the
    thread last rested on that brake (a rest ends the streak: after it the board goes on by itself, and counts again).
    The rest is found by its place in the log (decs: oldest first), not by its time stamp: stamps are whole seconds, so
    continues made in the rest's own second would be counted again after it."""
    last = -1
    for i, d in enumerate(decs):
        if d.get("decision") == "rest" and d.get("rest") == "brake" and is_continue_brake(d.get("reason")):
            last = i
    user = store.last_user_message(tid, msgs)
    return [d for d in decs[last + 1:] if d.get("decision") in ("continue", "approve", "answer") and not d.get("brake")
            and after_user(d, user)]


def brakes(tid: str, msgs: list[Message], decs: list[dict[str, Any]], now_s: float) -> tuple[str, str] | None:
    """Checked before every engine run. Returns ("rest", reason) when a brake hits, else None. A brake is never a
    question for the user: the thread rests, and the board goes on by itself at free_at (the user's policy keeps
    spending over its limits for the user, and a rest spends nothing).
    decs: this thread's logged decisions (oldest first)."""
    spent = spend_last_hour(tid, msgs, now_s, decs)          # runs AND the engine's own decision calls
    cap = policy.limit("agent_cost_per_hour")
    if spent > cap:
        return ("rest", f"budget: ${spent:.2f} spent in the last hour, over the ${cap:.2f} cap for one thread")
    hour = hour_decisions(decs, now_s)
    per_hour = decisions_per_hour()
    if len(hour) >= per_hour:
        return ("rest", f"brake: {len(hour)} engine decisions in the last hour (limit {per_hour})")
    streak = len(streak_decisions(tid, msgs, decs))
    in_a_row = int(policy.limit("continues_without_you"))
    if streak >= in_a_row:
        return ("rest", f"brake: {streak} automatic continues in a row (limit {in_a_row})")
    return None


def decisions_per_hour() -> int:
    """The per-hour brake's limit in whole decisions. Below one it is zero: the thread makes no engine decision at
    all."""
    return max(0, int(policy.limit("decisions_per_hour")))


INDEX_SKEW_S = 3600        # how far out of stamp order an appended entry may be and still be found in the hour


def hour_decisions(decs: list[dict[str, Any]], now_s: float) -> list[dict[str, Any]]:
    """The engine decisions the per-hour brake counts (the board's own rests and brakes are not among them), over the
    whole rolling hour. decs come from the thread's index, which keeps only its last store.INDEX_KEEP entries: when
    all of those are inside the hour, older entries of the same hour were cut off, so the hour is read again from the
    log itself (a run of the board's own rests must not push counted decisions out of the count). The index is in
    append order, which is not always stamp order (a backdated entry comes after newer ones), so "all inside the hour"
    is judged on the oldest stamp it holds, and a full index that reaches back less than INDEX_SKEW_S past the hour is
    read again too: an entry cut off before it may still carry a stamp inside the hour."""
    cut = now_s - 3600
    tid = next((d["thread"] for d in decs if isinstance(d.get("thread"), str)), None)
    if (len(decs) >= store.INDEX_KEEP and tid is not None
            and min(store.ts(d.get("at")) for d in decs) >= cut - INDEX_SKEW_S):
        decs = store.decisions_since(tid, cut)
    return [d for d in decs if d.get("decision") in COUNTED and not d.get("brake") and store.ts(d.get("at")) >= cut]


def free_at(reason: str, decs: list[dict[str, Any]], now_s: float) -> float:
    """When a thread a brake stopped may go on (seconds): the per-hour brake when enough of its decisions have left
    the hour, the streak after a fixed rest, the spend cap when it is looked at again."""
    if reason.startswith("budget"):
        return now_s + config.BUDGET_REST_SECS
    if is_continue_brake(reason):
        return now_s + config.STREAK_REST_SECS
    per_hour = decisions_per_hour()
    if per_hour < 1:
        # no decision may ever fit in the hour: nothing leaving it frees the thread, so it is looked at again like
        # the spend cap, not re-decided (and rested again) every minute
        return now_s + config.BUDGET_REST_SECS
    hour = sorted(store.ts(d.get("at")) for d in hour_decisions(decs, now_s))
    if len(hour) >= per_hour:
        # the oldest decisions that have to leave the hour before one more fits under the limit
        return max(now_s + 60, hour[len(hour) - per_hour] + 3600 + 30)
    return now_s + 60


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
