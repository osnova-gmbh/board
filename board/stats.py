"""The stats page's metrics: how many threads the board gets through, how big and complex they are, what they produce
(pull requests, reviews), and how often a decision still reached the user.

Every metric is a moving average over a trailing 7-day window. The page shows its value now, the value 7 days ago
(its trend), and the series over the chosen period (one point per hour for "day", per day for "week" and "month").

Sources, all read-only: the run ledger (board/usage.py), data/decisions.jsonl, the permission cards and messages in
state.json, and the archived messages in data/archive. Filters (engine, model, effort, repo, where, kind) select runs;
a thread counts when one of its runs in the window matches, and so do its decisions, pull requests and reviews.

What counts:
- threads: work threads (not the orchestrator, reviews or probes) with at least one run in the window.
- turns: agent runs of those threads; tokens: new input + cache writes + output of those runs (cache reads left out).
- complexity: the orchestrator's triage size on the thread (small 1, medium 2, large 3, hierarchical 4); a thread
  without one gets an estimate from its first message, counted as estimated.
- decisions that reached the user, by why: "engine" (the decision engine asked, paused, or parked the thread on the
  user), "orchestrator" (the orchestrator's own reply asked something and its row kept the question), "card" (a
  permission card the user answered or that waited for them), "failed" (a run broke off), "done" (the goal looked
  reached: accept as done). Not counted: a park on something outside the user (CI, another thread) or on the report
  alone, which needs nobody; the same decision made again on the same run (the user was told once); an orchestrator
  question its row dropped at once because it only repeated what the threads' own rows ask.
- pull requests: those the threads' answers name, by link or as "PR #12" / "pull request #12" (then in the
  repository the thread works in); merged when a sentence naming it says merged and not "not merged" or the like.
- reviews: answered reviews, by kind, each once (the review thread's own answer; the copy the reviewed thread keeps
  is not counted again), and those whose MUST FIX line names something.
"""
from __future__ import annotations

import json
import re
import threading
import time
from typing import Any

from . import config, quality, store, textrules, threads, usage

WINDOW = 7 * 86400
SIZE_SCORE = {"tiny": 1, "small": 1, "medium": 2, "large": 3, "hierarchical": 4}
# what the owner carried (the only things "Decisions reaching you" counts): a decision they took, or one still waiting on them
REASONS = ("owner", "escalation")
# what the supervisor put in front of the owner: every such item is an escalation, whoever raised it
SUPER_SURFACED = ("super-escalation", "super-inbox")


def super_surfaced(d: dict[str, Any]) -> bool:
    """A decision line that put an item in front of the owner through Super: an escalation Super recorded, or an
    orchestrator report Super raised to the owner's feed (a routine report it only counted stays out)."""
    k = d.get("decision")
    return k == "super-escalation" or (k == "super-inbox" and d.get("escalated") is True)
# what the board settled without the owner (completions, engine parks and pauses, failed runs, orchestrator handling):
# shown as automated events, never mixed into the owner's decisions
AUTOMATED = ("done", "engine", "orchestrator", "failed", "card")
PR_RE = re.compile(r"https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)")
PR_REF_RE = re.compile(r"(?i)(?<![\w/])(?:PR|pull request)\s*#(\d+)\b")
MERGED_RE = re.compile(r"(?i)\bmerged\b")
NOT_MERGED_RE = re.compile(r"(?i)(?:\b(?:not|never|nor|none|no|without)\b|n['’]t\b)[^\w,]*(?:\w+[^\w,]+){0,3}?merged\b"
                           r"|\bun-?merged\b|\bmerged\W{0,3}false\b"
                           r"|\b(?:to|will|would|can|could|should|must|until|before|once|if|when)\s+(?:be\s+|get\s+)?merged\b")
SENTENCE_RE = re.compile(r"(?<=[.!?;])\s+|\n")
PARK_NOBODY = ("outside", "report")     # a park on these needs nobody now (decisions.py park_ground)
RESTATED_SECS = 30                      # an orchestrator question dropped as a repeat this soon never stood on its row


# ---- the inputs ----------------------------------------------------------------------------------------------------

# gather() runs on the stats cache's thread and on request threads (periods.gather), so what it memoises is guarded
_memo_lock = threading.RLock()
_archive_memo: dict[str, tuple[float, list[dict[str, Any]]]] = {}


def archived_messages() -> list[dict[str, Any]]:
    """The messages of every file in data/archive, each file read again only when it changed."""
    out: list[dict[str, Any]] = []
    arch = config.DATA / "archive"
    if arch.is_dir():
        for a in sorted(arch.glob("*.json")):
            try:
                mt = a.stat().st_mtime
                with _memo_lock:
                    hit = _archive_memo.get(str(a))
                if hit is None or hit[0] != mt:
                    data = json.loads(a.read_text(encoding="utf-8"))
                    items = data.get("messages") if isinstance(data, dict) else data
                    hit = (mt, [m for m in items or [] if isinstance(m, dict) and m.get("thread")])
                    with _memo_lock:
                        _archive_memo[str(a)] = hit
            except (OSError, ValueError):
                continue
            out += hit[1]
    return out


def _messages(state: dict[str, Any]) -> list[dict[str, Any]]:
    msgs = list(state.get("messages") or [])
    seen = {m.get("id") for m in msgs}
    for m in archived_messages():
        if m.get("id") not in seen:
            msgs.append(m)
            seen.add(m.get("id"))
    return msgs


def _decision_log() -> list[dict[str, Any]]:
    out = []
    for p in store.log_files(config.DATA):         # the rotated months too
        with open(p, encoding="utf-8", errors="replace") as f:
            for line in f:
                if ('"ask-user"' in line or '"pause"' in line or '"park"' in line or '"complete"' in line
                        or '"failover"' in line or '"not-repeated"' in line or '"super-' in line
                        or '"cloud-merge"' in line or '"trunk-pr-merged"' in line):
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(d, dict):
                        out.append(d)
    return out


estimate_size = threads.estimate_size
MSG_KEYS = ("id", "thread", "answer", "answeredAt", "state", "review", "reviewThread", "limit", "by_orch", "at", "via", "principal")


def snapshot() -> dict[str, Any]:
    """What the metrics read of the live state, copied under the lock in a few milliseconds: a thread's size, the
    messages' answers and times (and each thread's first text, for a size estimate), the permission cards."""
    with store.lock:
        ths = {tid: {k: t.get(k) for k in ("size", "sizeEstimate", "created", "kind", "status", "episodeId") if k in t}
               for tid, t in (store.state.get("threads") or {}).items()}
        msgs, first = [], set()
        for m in store.state.get("messages") or []:
            row = {k: m[k] for k in MSG_KEYS if k in m}
            tid = m.get("thread")
            if tid and tid not in first and m.get("text"):
                first.add(tid)
                row["text"] = m["text"]
            msgs.append(row)
        perms = [{k: p.get(k) for k in ("at", "auto", "by", "thread", "state", "decidedAt", "endedAt")}
                 for p in store.state.get("permissions") or []]
    return {"threads": ths, "messages": msgs, "permissions": perms}


_memo: dict[tuple[str, str, str], tuple[int, Any]] = {}      # (what, message id, repo) -> (hash of its answer, result)


def clear_memos() -> None:
    with _memo_lock:
        _memo.clear()
        _archive_memo.clear()


def _memoized(what: str, m: dict[str, Any], ans: str, repo: str, compute: Any) -> Any:
    """A message's answer is read once: what it names or says doesn't change with the answer (so a metric rebuilt every
    few seconds doesn't parse thousands of answers again). compute(ans, repo) is called once per message and answer."""
    mid = m.get("id")
    if not mid:
        return compute(ans, repo)
    key, h = (what, str(mid), repo), hash(ans)
    with _memo_lock:
        hit = _memo.get(key)
    if hit is None or hit[0] != h:
        hit = (h, compute(ans, repo))           # computed outside the lock: two threads may both, to the same result
        with _memo_lock:
            _memo[key] = hit
    return hit[1]


def gather(state: dict[str, Any] | None = None, runs: dict[str, dict[str, Any]] | None = None,
           decisions: list[dict[str, Any]] | None = None,
           resolved: dict[str, tuple[float | None, Any]] | None = None) -> dict[str, Any]:
    """Everything the metrics need, as plain lists with epoch times. resolved: usage.resolve_own_runs of the timed runs,
    when the caller already worked it out."""
    if state is None:
        state = snapshot()
        msgs = _messages(state)
    else:
        msgs = list(state.get("messages") or [])
    if runs is None:
        runs, _ = usage.load()
    if decisions is None:
        decisions = _decision_log()
    threads = state.get("threads") or {}

    # run tokens: cumulative sessions (legacy Claude or resumed codex exec/cloud) are differenced by (engine, session or thread)
    timed_runs = {rid: r for rid, r in runs.items() if isinstance(r.get("at"), (int, float))}
    if resolved is None:
        resolved = usage.resolve_own_runs(timed_runs)
    run_list = []
    for rid, r in sorted(timed_runs.items(), key=lambda pair: float(pair[1]["at"])):
        own, _ = resolved.get(rid, (None, None))
        run_list.append(dict(r, own=own))

    # sizes: the orchestrator's, else an estimate from the thread's first message
    first: dict[str, str] = {}
    for m in msgs:
        if m.get("thread") and m["thread"] not in first and m.get("text"):
            first[m["thread"]] = m["text"]
    sizes = {}
    for tid, t in threads.items():
        s = t.get("size")
        est = t.get("sizeEstimate")         # recorded when the thread was made, else estimated now
        sizes[tid] = (s, False) if s in SIZE_SCORE else \
            (est if est in SIZE_SCORE else estimate_size(first.get(tid, "")), True)

    events: list[dict[str, Any]] = []       # owner burden: filled once the owner's actions are known (below)
    automated: list[dict[str, Any]] = []    # settled without the owner
    asks: list[dict[str, Any]] = []         # ask-user decisions: questions that surfaced to the owner
    failovers = []
    completions = []
    canonical_merges: dict[str, dict[str, Any]] = {}
    restated: list[float] = []      # the orchestrator's questions its row dropped as repeats (orch.drop_restated)
    told: dict[str, tuple[str, str]] = {}     # a thread's last decision for the user: its kind and the run it was on
    def when(d: dict[str, Any]) -> float:
        """A decision line's time: the stats cache read it once already ("_at", the same store.ts of "at")."""
        at = d.get("_at")
        return at if isinstance(at, (int, float)) else store.ts(d.get("at"))

    for d in sorted(decisions, key=lambda x: when(x) or 0):
        k, at, tid = d.get("decision"), when(d), str(d.get("thread") or "")
        if not at or not tid:
            continue
        if k in ("cloud-merge", "trunk-pr-merged") and d.get("repo") and type(d.get("pr")) is int:
            key = f"{str(d['repo']).lower()}#{d['pr']}"
            prev_m = canonical_merges.get(key)
            if prev_m is None or at < prev_m["merged"]:
                canonical_merges[key] = {"pr": key, "thread": tid, "merged": at}
            continue
        if k == "failover":         # a thread moved to another engine because its account ran out (continuity.py)
            failovers.append({"at": at, "thread": tid, "move": f"{d.get('from')}>{d.get('to')}",
                              "kind": str(d.get("kind") or "")})
        if k == "not-repeated":
            restated.append(at)
        if super_surfaced(d):       # the owner saw it: it counts like a question, answered or still open
            asks.append({"at": at, "thread": tid, "kind": "super"})
            continue
        if k not in ("ask-user", "pause", "park", "complete"):
            continue
        if k == "park" and d.get("park_on") in PARK_NOBODY:
            continue
        if k == "complete":
            completions.append({"at": at, "thread": tid})
        run = str((d.get("inputs") or {}).get("run") or "") if isinstance(d.get("inputs"), dict) else ""
        if run and told.get(tid) == (k, run):
            continue                # decided again on the same run with the same outcome: the user was told once
        told[tid] = (k, run)
        if k == "ask-user":
            asks.append({"at": at, "thread": tid})
        else:
            automated.append({"at": at, "thread": tid, "why": "done" if k == "complete" else "engine"})
    restated.sort()
    escalations = [{"at": a["at"], "thread": a["thread"], "kind": a.get("kind", "ask"), "answered": False} for a in asks]
    for p in state.get("permissions") or []:
        if not p.get("auto") or p.get("by") == "no answer":            # the user answered it, or it waited for them
            at = store.ts(p.get("at"))
            if at and p.get("thread"):
                if p.get("auto"):        # nobody answered it: it waited for the owner
                    escalations.append({"at": at, "thread": str(p["thread"]), "kind": "card", "answered": False})
                else:                    # surfaced to the owner; their click is counted as an owner action
                    escalations.append({"at": at, "thread": str(p["thread"]), "kind": "card",
                                        "answered": bool(store.ts(p.get("decidedAt"))) or p.get("state") not in ("waiting", "deciding")})
    # the repository a thread works in (its latest run's), for a pull request its answer names only by number
    repo_of: dict[str, str] = {}
    for r in sorted((r for r in run_list), key=lambda x: float(x.get("at") or 0.0)):
        rp = str(r.get("repo") or "")
        if rp.count("/") == 1 and not rp.startswith(("folder:", "(")):
            repo_of[str(r.get("thread"))] = rp
    # a review is counted on its review thread; the reviewed thread's copy names that thread in "reviewThread"
    review_threads = {str(m.get("thread")) for m in msgs if m.get("review") and not m.get("reviewThread")}
    prs: dict[str, dict[str, Any]] = {}
    reviews = []
    owner_actions: list[dict[str, Any]] = []
    for m in msgs:
        tid, ans, at = str(m.get("thread") or ""), m.get("answer") or "", store.ts(m.get("answeredAt"))
        if not at or not tid:
            continue
        if m.get("state") == "failed" and not m.get("limit") and tid != "ORCH" and not m.get("review"):
            automated.append({"at": at, "thread": tid, "why": "failed"})
        if m.get("state") != "answered" or not ans:
            continue
        if tid == "ORCH" and not m.get("by_orch"):
            nobody = _memoized("needs", m, ans, "", lambda a, r: textrules.is_none(textrules.parse_summary(a).get("needs") or ""))
            if not nobody and not _near(restated, at):
                automated.append({"at": at, "thread": tid, "why": "orchestrator"})
        if m.get("review") and str(m.get("reviewThread") or "") not in review_threads:
            must = _memoized("must", m, ans, "", lambda a, r: (textrules.parse_summary(a).get("must_fix") or "").strip())
            reviews.append({"at": at, "thread": tid, "kind": str(m["review"]),
                            "mustFix": bool(must) and not re.match(r"(?i)^(nothing|none|-)\b", must)})
        for key, merged in _memoized("pr", m, ans, repo_of.get(tid, ""), pr_mentions):
            pr = prs.setdefault(key, {"pr": key, "thread": tid, "opened": at, "merged": None})
            pr["opened"] = min(pr["opened"], at)
            if merged and (pr["merged"] is None or at < pr["merged"]):
                pr["merged"] = at
    # how the user answered: a click on a button, or words typed (the page says so in "via"); old messages say nothing
    answers = [{"at": store.ts(m.get("at")), "thread": str(m.get("thread") or ""), "via": m["via"]}
               for m in msgs if m.get("via") in ("button", "typed") and store.ts(m.get("at"))]
    # the owner's own actions: a click on a button, or words they typed on a work thread (not to the orchestrator)
    owner_actions.extend({"at": store.ts(msg["at"]), "thread": str(msg.get("thread") or "")}
                         for msg in msgs if msg.get("principal") == "user" and msg.get("at") and msg.get("thread")
                         and (msg.get("via") == "button" or (msg.get("via") == "typed" and msg.get("thread") != "ORCH")))
    live = {str(m.get("id")) for m in msgs}              # what was memoised for a message that is gone is dropped
    with _memo_lock:
        for mkey in [k for k in _memo if k[1] not in live]:
            del _memo[mkey]
    # what the decider split and the card wait read: the supervisors' messages, and every card that reached the owner
    supervisor_msgs = [{"at": at, "thread": str(m.get("thread") or "")} for m in msgs
                       if str(m.get("principal") or "").startswith("supervisor:") and (at := store.ts(m.get("at")))]
    cards = []
    for p in state.get("permissions") or []:
        at = store.ts(p.get("at"))
        if not at or not p.get("thread") or (p.get("auto") and p.get("by") != "no answer"):
            continue
        end = store.ts(p.get("decidedAt")) or store.ts(p.get("endedAt"))
        cards.append({"at": at, "thread": str(p["thread"]), "end": end, "waiting": p.get("state") in ("waiting", "deciding")})
        if not p.get("auto") and store.ts(p.get("decidedAt")):
            owner_actions.append({"at": store.ts(p["decidedAt"]), "thread": str(p["thread"]), "source": "permission"})
    owner_actions.sort(key=lambda a: a["at"])
    # Match each reply to one question. Permission clicks settle only their own card.
    pending: dict[str, list[dict[str, Any]]] = {}
    for e in escalations:
        tid = e["thread"]
        e["source"] = "permission" if e["kind"] == "card" else "super" if e["kind"] == "super" or tid == "ORCH" else "thread"
        if e["kind"] in ("ask", "super"):
            pending.setdefault(tid, []).append(e)
    for queue in pending.values():
        queue.sort(key=lambda question: question["at"], reverse=True)
    for action in owner_actions:
        tid = action["thread"]
        questions = pending.get(tid)
        source = action.get("source", "owner")
        if source == "owner" and questions and questions[-1]["at"] <= action["at"]:
            question = questions.pop()
            question["answered"] = True
            continue
        if source == "owner":
            events.append({**action, "why": "owner", "source": source})
    for e in escalations:
        events.append({"at": e["at"], "thread": e["thread"], "source": e["source"],
                       "why": "owner" if e["answered"] else "escalation"})
    events.sort(key=lambda e: e["at"])
    return {"runs": run_list, "events": events, "automatedEvents": automated, "escalations": escalations, "prs": list(prs.values()), "canonicalMerges": list(canonical_merges.values()),
            "supervisorMessages": supervisor_msgs, "cards": cards,
            "completions": completions, "reviews": reviews, "sizes": sizes,
            "reviewDecisions": decisions, "ownerActions": owner_actions, "failovers": failovers, "answers": answers}


def review_results(decisions: list[dict[str, Any]], lo: float, hi: float) -> tuple[list[dict[str, Any]], int]:
    """Keep the latest observed result per review/head (or run), with conflicting revisions counted."""
    def at(d: dict[str, Any]) -> float:
        return d.get("_at") or store.ts(d.get("at"))

    results: dict[tuple[Any, Any, Any], dict[str, Any]] = {}
    conflicts: set[tuple[Any, Any, Any]] = set()
    for d in sorted((d for d in decisions if d.get("decision") == "review-result" and d.get("from") and at(d) < hi), key=at):
        key = (d["from"], d.get("review"), d.get("headSha") or d.get("run") or at(d))
        previous = results.get(key)
        if previous:
            if all(previous.get(k) == d.get(k) for k in ("failed", "passed", "must_count", "should_count", "verdict", "must_fix")):
                continue
            if lo <= at(d):
                conflicts.add(key)
        results[key] = d
    return [d for d in results.values() if lo <= at(d)], len(conflicts)


def _near(times: list[float], at: float) -> bool:
    """A time in the sorted list within RESTATED_SECS after at (or a second before). The time is used up: one dropped
    repeat removes one question, never two answered close together."""
    import bisect
    i = bisect.bisect_left(times, at - 1)
    if i < len(times) and times[i] <= at + RESTATED_SECS:
        del times[i]
        return True
    return False


def pr_mentions(text: str, repo: str = "") -> list[tuple[str, bool]]:
    """The pull requests an answer names, 'owner/name#n', each with whether a sentence naming it says it is merged. A
    number without a link ("PR #12") is in the thread's repository; without one it is not counted."""
    out: dict[str, bool] = {}
    for line in SENTENCE_RE.split(text or ""):
        keys = [f"{o}/{r}#{n}".lower() for o, r, n in PR_RE.findall(line)]
        if repo:
            keys += [f"{repo}#{n}".lower() for n in PR_REF_RE.findall(line)]
        merged = bool(MERGED_RE.search(line)) and not NOT_MERGED_RE.search(line)
        for k in keys:
            out[k] = out.get(k, False) or merged
    return list(out.items())


# ---- one window ----------------------------------------------------------------------------------------------------

def _match(r: dict[str, Any], flt: dict[str, set[str]]) -> bool:
    return all(usage._value(r, d) in vals for d, vals in flt.items())


def decision_sources(events: list[dict[str, Any]], days: float, n: int) -> dict[str, Any]:
    """Use the same window and active thread denominator as the headline rates."""
    result = {}
    for source in ("permission", "thread", "super", "owner"):
        count = sum(e.get("source", "owner") == source for e in events)
        result[source] = {
            "count": count, "perHour": round(count / days / 24, 3),
            "perDay": round(count / days, 2), "perThread": round(count / n, 2) if n else None,
        }
    return result


def window(data: dict[str, Any], lo: float, hi: float, flt: dict[str, set[str]]) -> dict[str, Any]:
    """The metrics over [lo, hi)."""
    days = (hi - lo) / 86400
    rs = [r for r in data["runs"] if lo <= r["at"] < hi and _match(r, flt)]
    allowed = {str(r.get("thread")) for r in rs}
    work = [r for r in rs if r.get("kind") == "work"]
    wt = {str(r.get("thread")) for r in work}
    n = len(wt)
    toks = [r["own"] for r in work if isinstance(r.get("own"), (int, float))]
    tok_threads = {str(r.get("thread")) for r in work if isinstance(r.get("own"), (int, float))}
    sizes = [data["sizes"].get(t, ("small", True)) for t in wt]
    hours = sum(max(0.0, min(float(r.get("end") or r["at"]), hi) - r["at"]) for r in rs) / 3600
    # with no filter every decision counts (also those of a thread whose runs are older than the window)
    keep = (lambda tid: True) if not flt else (lambda tid: tid in allowed)
    ev = [e for e in data["events"] if lo <= e["at"] < hi and keep(e["thread"])]
    why = {k: sum(1 for e in ev if e["why"] == k) for k in REASONS}
    auto = [e for e in data.get("automatedEvents") or [] if lo <= e["at"] < hi and keep(e["thread"])]
    auto_by = {k: sum(1 for e in auto if e["why"] == k) for k in AUTOMATED}
    esc = [e for e in data.get("escalations") or [] if lo <= e["at"] < hi and keep(e["thread"])]
    ev_work = [e for e in ev if e["thread"] in wt]
    ev_orch = [e for e in ev if e["thread"] == "ORCH"]
    ev_stale = [e for e in ev if e["thread"] not in wt and e["thread"] != "ORCH"]
    prs_o = [p for p in data["prs"] if lo <= p["opened"] < hi and keep(p["thread"])]
    canon_m = [p for p in data.get("canonicalMerges") or [] if lo <= p["merged"] < hi and keep(p["thread"])]
    prs_m = [p for p in data["prs"] if p["merged"] and lo <= p["merged"] < hi and keep(p["thread"])]
    swarm_prs = canon_m if canon_m else prs_m
    pr_threads = {p["thread"] for p in swarm_prs if p.get("thread")}
    comp_threads = {c["thread"] for c in data.get("completions") or [] if lo <= c["at"] < hi and keep(c["thread"]) and c["thread"] not in config.ORCH_LIKE}
    no_pr_comp = comp_threads - pr_threads
    weight_of = lambda tid: SIZE_SCORE.get(data["sizes"].get(tid, ("small", True))[0], 1)
    # a thread whose pull request merged at any time is delivered by that merge, not again by its completion
    no_pr_comp -= {p["thread"] for p in data.get("canonicalMerges") or [] if p.get("thread")}
    swarm_pts = sum(weight_of(p["thread"]) for p in swarm_prs) + sum(weight_of(tid) for tid in no_pr_comp)
    structured, conflicts = review_results(data.get("reviewDecisions", []), lo, hi)
    covered_reviewers = {d["from"] for d in data.get("reviewDecisions", []) if d.get("decision") == "review-result"
                         and d.get("from") and (d.get("_at") or store.ts(d.get("at"))) < hi}
    rv = [x for x in data["reviews"] if lo <= x["at"] < hi and keep(x["thread"]) and x["thread"] not in covered_reviewers]
    text_reviews = len(rv)
    rv.extend({"kind": str(d.get("review") or "(unknown)"), "mustFix": (d.get("must_count") or 0) > 0}
              for d in structured if not d.get("failed") and keep(d["from"]))
    kinds: dict[str, int] = {}
    for x in rv:
        kinds[x["kind"]] = kinds.get(x["kind"], 0) + 1
    fo = [x for x in data.get("failovers") or [] if lo <= x["at"] < hi and keep(x["thread"])]
    moves: dict[str, int] = {}
    for x in fo:
        moves[x["move"]] = moves.get(x["move"], 0) + 1
    ans = [a for a in data.get("answers") or [] if lo <= a["at"] < hi and keep(a["thread"])]
    typed = sum(1 for a in ans if a["via"] == "typed")
    rnd = lambda v, k=2: round(v, k) if v is not None else None
    return {
        "threads": n, "threadsPerDay": rnd(n / days), "threadsPerHour": rnd(n / days / 24, 3),
        "turnsPerThread": rnd(len(work) / n, 1) if n else None,
        "tokensPerThread": round(sum(toks) / len(tok_threads)) if tok_threads else None,
        "complexity": rnd(sum(SIZE_SCORE[s] for s, _ in sizes) / n) if n else None,
        "complexityEstimated": sum(1 for _, est in sizes if est),
        "decisionsBySource": decision_sources(ev, days, n),
        "decisions": len(ev), "decisionsBy": why,
        "observedOwnerActions": why["owner"], "ownerActions": why["owner"],
        "escalationsToOwner": len(esc), "openEscalations": why["escalation"],
        "automatedEvents": len(auto), "automatedBy": auto_by,
        "decisionBasis": "owner actions + open escalations; automated events excluded",
        "decisionsScope": {"work": len(ev_work), "orch": len(ev_orch), "stale": len(ev_stale)},
        "decisionsPerDay": rnd(len(ev) / days), "decisionsPerHour": rnd(len(ev) / days / 24, 3),
        "decisionsPerThread": rnd(len(ev) / n) if n else None,
        "decisionsPerActiveThread": rnd(len(ev) / n) if n else None,
        "decisionsPerWorkHour": rnd(len(ev) / hours) if hours > 0.01 else None,
        "powerOfSwarm": rnd(swarm_pts / days) if (n or swarm_pts) else None,
        "swarmPoints": swarm_pts,
        "agentHours": rnd(hours, 1), "runs": len(rs),
        "prsOpened": len(prs_o), "prsMerged": len(canon_m) if data.get("canonicalMerges") else len(prs_m),
        "prOpenBasis": "answer mentions", "prMergeBasis": "recorded merges" if data.get("canonicalMerges") else "answer mentions",
        "reviews": len(rv), "reviewsBy": kinds, "reviewsMustFix": sum(1 for x in rv if x["mustFix"]),
        "reviewsFromAnswerText": text_reviews, "reviewConflicts": conflicts,
        "failovers": len(fo), "failoversBy": moves,
        "answersClicked": len(ans) - typed, "answersTyped": typed, "typedShare": rnd(typed / len(ans)) if ans else None,
    }


SERIES_KEYS = ("threadsPerDay", "decisionsPerThread", "decisionsPerDay", "powerOfSwarm",
               "turnsPerThread", "tokensPerThread", "complexity",
               "prsOpened", "prsMerged", "reviews", "decisionsPerHour", "decisionsPerWorkHour", "failovers")


def report(period: str = "week", filters: dict[str, list[str]] | None = None, data: dict[str, Any] | None = None,
           now: float | None = None, legacy=None) -> dict[str, Any]:
    """The page's numbers: each metric now (7-day window ending now), 7 days earlier, and as a series over the
    period (a 7-day window ending at every hour or day)."""
    period = period if period in usage.PERIODS else "week"
    flt = {k: set(v) for k, v in (filters or {}).items() if k in usage.DIMS and v}
    data = data if data is not None else gather()
    now = time.time() if now is None else now
    n_points, step = usage.PERIODS[period]
    ends = [now - (n_points - 1 - i) * step for i in range(n_points)]
    points = [window(data, e - WINDOW, e, flt) for e in ends]
    cur, before = points[-1], window(data, now - 2 * WINDOW, now - WINDOW, flt)
    fmt = "%H:00" if step == 3600 else "%a %d %b"
    return {
        "period": period, "window": "7 days", "filters": {k: sorted(v) for k, v in flt.items()},
        "now": cur, "before": before, "quality": quality.summary(hi=now) if legacy is None else legacy,
        "series": {"labels": [time.strftime(fmt, time.localtime(e)) for e in ends],
                   **{k: [p[k] for p in points] for k in SERIES_KEYS}},
        "reasons": list(REASONS), "automatedReasons": list(AUTOMATED),
    }
