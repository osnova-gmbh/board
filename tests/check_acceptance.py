"""Check the 'Done when' list against the LIVE board (state via the API, data\\decisions.jsonl, the source, the settings).
Each line is PASS, FAIL, or OPEN (nothing live to judge yet). Exit code 1 when anything FAILs.
run_checks() takes all its inputs as arguments, so tests feed it bad fixtures and must see FAIL.
Usage:  python -I tests\\check_acceptance.py
"""
import calendar
import collections
import json
import pathlib
import re
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent.parent
KINDS = ("continue", "review", "ask-user", "complete", "pause", "spawn")
LOGGED = (*KINDS, "engine-failed")          # every engine attempt failed: still the run's one logged outcome
EVENT_GRACE_S = 60                           # the board flushes every 10 s; a minute late is late
PROBE_MAX_OPEN_S = 1800                      # a probe still open after 30 min is stuck, not "in progress"


def iso(s):
    try:
        return float(calendar.timegm(time.strptime(s[:19], "%Y-%m-%dT%H:%M:%S")))
    except (TypeError, ValueError):
        return 0.0


def plain(x):
    return " ".join(str(x or "").split())


def run_checks(state, decs, src, settings, now_s):
    """All acceptance checks. Returns [(PASS|FAIL|OPEN, name, detail)]."""
    out = []

    def check(name, ok, detail):
        out.append(("OPEN" if ok is None else "PASS" if ok else "FAIL", name, detail))

    new = [d for d in decs if d.get("source")]                        # the new engine always writes "source"
    live_from = min((d["at"] for d in new), default="9999")
    msgs, threads = state["messages"], state["threads"]
    o = threads.get("ORCH") or {}
    orch_busy = o.get("run") == "running" or any(m["thread"] == "ORCH" and m.get("state") == "queued" for m in msgs)
    levels = (settings.get("events") or {}).get("levels") or {}

    # 1. no fixed keep-going text, in the source or in anything sent since the engine went live
    hits = [ln.strip() for ln in src.splitlines() if "Keep going toward the goal" in ln]
    sent = [m["id"] for m in msgs if m.get("at", "") >= live_from and re.search(r"(?i)keep going toward the goal", m.get("text") or "")]
    check("no 'Keep going toward the goal' text is produced", not hits and not sent,
          f"source: {len(hits)} exact hits; messages since {live_from}: {len(sent)}")

    # 2. every finished run since go-live has exactly one decision (runs that can't have one are named, not hidden)
    by_run = collections.Counter(d["inputs"]["run"] for d in new if (d.get("inputs") or {}).get("run") and d["decision"] in LOGGED)
    dup = {k: v for k, v in by_run.items() if v > 1}
    missing, excused = [], []
    for m in msgs:
        t = threads.get(m["thread"]) or {}
        # not agent runs of a work thread: ORCH, probe and review threads (they hand back to their parent), the parent's
        # review placeholder (answered by the review thread's result), and "compact the conversation" (housekeeping)
        if (m.get("state") != "answered" or m.get("answeredAt", "") < live_from or m["thread"] == "ORCH"
                or t.get("kind") in ("probe", "review") or m.get("reviewThread") or m.get("compact") or m["id"] in by_run):
            continue
        later = [x for x in msgs if x["thread"] == m["thread"] and x.get("at", "") > m.get("at", "") and x["id"] != m["id"]]
        if not later and t.get("deciding"):
            excused.append(m["id"])                    # the engine is deciding this run right now
        elif any(x.get("at", "") <= m.get("answeredAt", "") or not x.get("by_orch") for x in later[:1]) or t.get("waitingProbe"):
            excused.append(m["id"])                    # a message was already queued (or the user wrote): that one goes first
        elif any(d.get("decision") == "superseded" and d.get("thread") == m["thread"] and d["at"] >= m.get("answeredAt", "") for d in new):
            excused.append(m["id"])
        else:
            missing.append(f"{m['thread']}/{m['id']}")
    check("exactly one decision per finished run", (not dup and not missing) if by_run or missing else None,
          f"{len(by_run)} runs decided; duplicates: {dup or 'none'}; without a decision: {missing or 'none'}; "
          f"excused (queued/user message first, or deciding now): {len(excused)}")

    # 3. every decision carries a real reason
    decided = [d for d in new if d["decision"] in KINDS]
    bad_reason = [d for d in decided if len(plain(d.get("reason")).strip(" .·")) < 4
                  or re.fullmatch(r"\s*(<[^>]*>|n/?a|\?+|\.+|ok|yes|no|fine|because|-|none|nothing)\s*\.?", plain(d.get("reason")), re.I)]
    check("every engine decision has a real reason", not bad_reason if decided else None, f"{len(bad_reason)} without, of {len(decided)}")

    # 4. the thread acts on it: a continue is followed by exactly that instruction, a review by that review
    cont = [d for d in new if d["decision"] == "continue"]
    acted = [d for d in cont if any(m["thread"] == d["thread"] and plain(m.get("text")) == plain("Decision: " + d.get("message", ""))
                                     for m in msgs)]
    revs = [d for d in new if d["decision"] == "review"]
    rev_ok = [d for d in revs if any(m["thread"] == d["thread"] and m.get("review") == d.get("review") and m.get("at", "") >= d["at"][:19]
                                      for m in msgs)]
    check("continue and review decisions are carried out", (len(acted) == len(cont) and len(rev_ok) == len(revs)) if cont or revs else None,
          f"continue: {len(acted)} of {len(cont)} sent word for word; review: {len(rev_ok)} of {len(revs)} started")

    # 5. the row shows the LATEST decision, and waiting threads have buttons
    last = {}
    for d in new:
        if d["decision"] in LOGGED:
            last[d["thread"]] = d
    wrong = [f"{k}: row {(threads[k].get('lastDecision') or {}).get('kind')} vs log {d['decision']}" for k, d in last.items()
             if k in threads and (threads[k].get("lastDecision") or {}).get("kind") != d["decision"]]
    check("each row shows its latest logged decision", not wrong if last else None, f"{len(last)} threads checked; mismatches: {wrong or 'none'}")
    waiting = {k: t for k, t in threads.items() if k != "ORCH" and t.get("status") == "need" and t.get("run") != "running"
               and not t.get("deciding") and not t.get("waitingProbe")}
    need_own = [k for k, t in waiting.items() if (t.get("lastDecision") or {}).get("kind") in ("pause", "ask-user") and not t.get("options")]
    no_any = [k for k, t in waiting.items() if not t.get("options") and not t.get("complete") and t.get("driver") != "board"]
    check("every waiting thread has action buttons", not need_own and not no_any,
          f"{len(waiting)} waiting; pause/ask-user rows without their own buttons: {need_own or 'none'}; "
          f"rows with no button at all: {no_any or 'none'}")

    # 6. ask-user / pause / complete reach ORCH by importance: sent, dropped because the user already answered, or still
    #    waiting INSIDE its level's delay. A waiting event past its deadline while ORCH is idle is a failure.
    ev_msgs = [m for m in msgs if m["thread"] == "ORCH" and m.get("event")]
    pending = (state.get("orchEvents") or {}).get("pending") or []
    need_ev = [d for d in new if d["decision"] in ("ask-user", "pause", "complete") and d.get("importance") and d["thread"] != "ORCH"]

    def delay(level):
        return float((levels.get(level) or {}).get("delay_s", max([float(v.get("delay_s", 0)) for v in levels.values()] or [3600])))

    overdue = [f"{e['thread']} [{e.get('level')}] {round(now_s - e['at'] - delay(e.get('level')))} s late" for e in pending
               if not orch_busy and now_s > e["at"] + delay(e.get("level")) + EVENT_GRACE_S]

    def user_wrote_after(d):
        """The user answered the thread itself BEFORE the next event message went out: dropped on purpose."""
        nxt = min((m.get("at", "") for m in ev_msgs if m.get("at", "") >= d["at"][:19]), default="9999")
        return any(m["thread"] == d["thread"] and not m.get("by_orch") and not m.get("review") and not m.get("compact")
                   and not m.get("from_agent") and d["at"][:19] <= m.get("at", "") <= nxt for m in msgs)

    answered_first = [d for d in need_ev if user_wrote_after(d)]
    lost = [f"{d['thread']} {d['decision']} {d['at']}" for d in need_ev if d not in answered_first
            and not any(e["thread"] in (d["thread"], (threads.get(d["thread"]) or {}).get("spawned_by")) for e in pending)
            and not any(m.get("at", "") >= d["at"][:19] and re.search(rf"\b{d['thread']}\b", m.get("text") or "") for m in ev_msgs)]
    check("ask-user / pause / complete reach ORCH by importance", (not lost and not overdue) if need_ev or pending else None,
          f"{len(need_ev)} importance-tagged decisions; {len(ev_msgs)} event messages; {len(pending)} waiting; "
          f"answered by you first (dropped on purpose): {len(answered_first)}; not delivered: {lost or 'none'}; "
          f"overdue while ORCH idle: {overdue or 'none'}")

    # 7. spawn: each spawn decision made exactly one probe, and every finished probe's result reached its parent
    spawns = [d for d in new if d["decision"] == "spawn"]
    probes = {k: t for k, t in threads.items() if t.get("kind") == "probe"}
    no_probe = [d.get("probe") or "?" for d in spawns if d.get("probe") not in probes]
    extra = [k for k in probes if k not in {d.get("probe") for d in spawns}]
    back = {d.get("from") for d in decs if d.get("decision") == "probe-result" or (d.get("source") == "probe" and d.get("from"))}
    done_no_back = [k for k, t in probes.items() if t.get("probeDone") and k not in back]
    stuck = [k for k, t in probes.items() if not t.get("probeDone") and now_s - iso(t.get("created", "")) > PROBE_MAX_OPEN_S]
    still_waiting = [k for k, t in probes.items() if t.get("probeDone") and k in back
                     and (threads.get(t.get("spawned_by")) or {}).get("waitingProbe") == k]
    running = [k for k, t in probes.items() if not t.get("probeDone") and k not in stuck]
    bad = no_probe or extra or done_no_back or stuck or still_waiting
    check("a spawn creates one probe and its result goes back",
          False if bad else (None if not spawns or running else True),
          f"{len(spawns)} spawn decisions, {len(probes)} probes, {len(back & set(probes))} results returned; "
          f"without a probe: {no_probe or 'none'}; probes without a spawn: {extra or 'none'}; "
          f"finished but not returned: {done_no_back or 'none'}; parent still waiting after return: {still_waiting or 'none'}; "
          f"open over {PROBE_MAX_OPEN_S // 60} min: {stuck or 'none'}; running: {running or 'none'}"
          + ("" if spawns else " (no live spawn yet)"))
    return out


def main():
    import urllib.request
    # the board's own code: the board package and board/core/ (server.py in the root only launches board/core/server.py)
    src = "\n".join(f.read_text(encoding="utf-8") for f in [*sorted((HERE / "board").glob("*.py")), *sorted((HERE / "board" / "core").glob("*.py"))])
    state = json.load(urllib.request.urlopen("http://127.0.0.1:7820/api/state", timeout=10))
    decs = [json.loads(ln) for ln in (HERE / "data" / "decisions.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
    try:
        settings = json.loads((HERE / "board-settings.example.json").read_text(encoding="utf-8"))
    except Exception:
        settings = {}
    out = run_checks(state, decs, src, settings, time.time())
    for r in out:
        print(f"{r[0]:4}  {r[1]}: {r[2]}")
    return 1 if any(r[0] == "FAIL" for r in out) else 0


if __name__ == "__main__":
    sys.exit(main())
