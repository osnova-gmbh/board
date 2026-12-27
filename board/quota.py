"""Yellow/Red: each subscription's real usage and reset, read where the provider says it, and what the board does with
it (docs/research/quota-telemetry-throttling.md, section 7, phases 1, 3 and 4).

  see(engine, ev)          a line of a run's stream: Claude's rate_limit_event (utilization 0..1, resetsAt, status,
                           unifiedWindows), Codex's token_count (rate_limits.primary/secondary used_percent) and its
                           app-server account/rateLimits/updated (usedPercent, windowDurationMins, resetsAt) are kept
                           per account and window in store.state["quota"]
  codex_session(path)      the last token_count of a Codex session file (~/.codex/sessions), after a codex exec run
  level(engine)            "green", "yellow" (about 80 % of a window used, or Claude's allowed_warning) or "red"
                           (about 95 %, or rejected). A window whose reset has passed counts no more
  route(engine, kind)      the engine a NEW thread or review goes to: the given one unless it is Yellow or Red and an
                           engine of the owner's order for that kind is greener; never "none" (total work never slows:
                           when every engine is Yellow, the work still starts). With expiring-quota preference enabled,
                           eligible Green subscriptions with spare allowance are ordered by their next reset.
  prefer(candidates)       the same for a list of review candidates: the greenest ones, in their order
  red_handover(tid, t)     at a turn boundary (the run just answered) a thread on a Red engine moves to the next engine
                           of the owner's order that is not Red: work in progress committed on its branch, a
                           hand-over note for its next message (continuity.wip_commit, continuity.handover_note)

Settings (board-settings.json "continuity"): "yellow": 80, "red": 95 (percent of a window), "quota": false turns all of
this off. Only with continuity enabled does anything move; the readings are kept either way (GET /api/quota)."""
import datetime
import json
import math
import os
import subprocess
import tempfile
import threading
import urllib.request
import re
import time
import uuid
from typing import Any

from . import agents, cloud, config, continuity, engines, ownbranches, reset_schedule, store
from .shapes import Thread

YELLOW, RED = 80.0, 95.0
MARGIN_SECS = 90                      # a window counts this long past its reset, then it is gone
HOLD_SECS = 81 * 60                   # a stale reading without a reported reset keeps its level this long: the longest
                                      # calm probe interval plus the waits of three failed refreshes
LEVELS = ("green", "yellow", "red")


def _num(v: Any) -> float | None:
    try:
        n = float(v) if v is not None and v != "" else None
        return n if n is not None and math.isfinite(n) else None
    except (TypeError, ValueError):
        return None


def _epoch(v: Any) -> float:
    """A reset as Unix seconds: epoch seconds (or milliseconds), or an ISO stamp; 0 when none."""
    n = _num(v)
    if n is not None:
        return n / 1000 if n > 1e12 else n
    if isinstance(v, str):
        try:
            dt = datetime.datetime.fromisoformat(v)
            return dt.timestamp() if dt.tzinfo else 0.0
        except (ValueError, OverflowError, OSError):
            pass
    return 0.0


def thresholds() -> tuple[float, float]:
    s = continuity.settings()
    y, r = _num(s.get("yellow")), _num(s.get("red"))
    y = y if y is not None and 0 < y <= 100 else YELLOW
    r = r if r is not None and y < r <= 100 else max(RED, y)
    return y, r


def on() -> bool:
    """Whether the controller moves work: continuity is on and "quota" isn't set to false."""
    return continuity.enabled() and continuity.settings().get("quota", True) is not False


# ---- reading ---------------------------------------------------------------------------------------------------------

def _claude(ev: dict[str, Any]) -> list[dict[str, Any]]:
    info = ev.get("rate_limit_info") or ev.get("rateLimitInfo") or {}
    if not isinstance(info, dict):
        return []
    out: list[dict[str, Any]] = []
    status = str(info.get("status") or "")
    wins = info.get("unifiedWindows") or info.get("unified_windows") or {}
    if isinstance(wins, dict):
        for name, w in wins.items():
            if isinstance(w, dict) and _num(w.get("utilization")) is not None:
                out.append({"window": str(name), "used": _num(w.get("utilization")) * 100,  # type: ignore[operator]
                            "resets": _epoch(w.get("resetsAt") or w.get("resets_at"))})
    name = str(info.get("rateLimitType") or info.get("rate_limit_type") or "")
    util = _num(info.get("utilization"))
    resets = _epoch(info.get("resetsAt") or info.get("resets_at"))
    if util is not None or status in ("allowed_warning", "rejected"):
        win = name or "unified"
        out = [w for w in out if w["window"] != win]
        out.append({"window": win, "used": (util * 100) if util is not None else None, "resets": resets, "status": status})
    return out


def _codex_windows(rl: Any, camel: bool) -> list[dict[str, Any]]:
    if not isinstance(rl, dict):
        return []
    out: list[dict[str, Any]] = []
    for slot in ("primary", "secondary"):
        w = rl.get(slot)
        if not isinstance(w, dict):
            continue
        used = _num(w.get("usedPercent" if camel else "used_percent"))
        if used is None:
            continue
        mins = _num(w.get("windowDurationMins" if camel else "window_minutes"))
        resets = _epoch(w.get("resetsAt" if camel else "resets_at"))
        if not resets and _num(w.get("resets_in_seconds")) is not None:
            resets = time.time() + float(w["resets_in_seconds"])
        out.append({"window": f"{int(mins)}m" if mins else slot, "used": used, "resets": resets})
    return out


def samples(ev: Any) -> list[dict[str, Any]]:
    """The usage windows a stream line names: [{"window", "used" (percent or None), "resets" (epoch), "status"?}]."""
    if not isinstance(ev, dict):
        return []
    if ev.get("type") == "rate_limit_event":
        return _claude(ev)
    p = ev.get("payload") if ev.get("type") == "event_msg" else ev
    if isinstance(p, dict) and p.get("type") == "token_count":
        return _codex_windows(p.get("rate_limits"), camel=False)
    res = ev.get("result")
    if ev.get("method") == "account/rateLimits/updated" or (isinstance(res, dict) and ("rateLimits" in res or "rateLimitsByLimitId" in res)):
        body = ev.get("params") if ev.get("method") else res
        by_id = body.get("rateLimitsByLimitId") if isinstance(body, dict) else None
        rl = (by_id or {}).get(engines.CODEX) if isinstance(by_id, dict) else None
        return _codex_windows(rl or (body.get("rateLimits") if isinstance(body, dict) else None), camel=True)
    return []


def record(engine: str, got: list[dict[str, Any]], source: str = "") -> None:
    """Keeps the windows read for the engine's account (the newest reading of each window). Under the lock."""
    acc = continuity.account(engine)
    if not acc or not got:
        return
    box = store.state.setdefault("quota", {}).setdefault(acc, {})
    now = store.now()
    for w in got:
        key = str(w["window"])
        prev = box.get(key, {})
        used = _num(w.get("used"))
        if used is not None and not 0 <= used <= 100:
            continue
        reset = _num(w.get("resets"))
        resets = continuity._stamp(reset) if reset and 0 < reset < 253402300800 else ""
        if not resets and acc == engines.CODEX and continuity._secs(prev.get("resets", "")) > time.time():
            resets = prev["resets"]  # sparse app-server notification
        row = dict(w, used=used, resets=resets, status=w.get("status", ""), at=now, source=source,
                   basis=w.get("basis", "subscription_allowance"))
        age = continuity._secs(now) - continuity._secs(prev.get("at", ""))
        old = _num(prev.get("used"))
        if (resets and resets == prev.get("resets") and used is not None and old is not None
                and used >= old and 0 < age <= freshness(acc)):
            rate = (used - old) * 3600 / age
            row["pctPerHour"] = round(rate, 3)
            if rate > 0:
                row["estMinutesToRed"] = round(max(0, thresholds()[1] - used) * 60 / rate, 1)
        box[key] = row


def _active(acc: str) -> bool:
    with store.lock:
        return any(continuity.account(str(t.get("cloudProvider") or t.get("engine"))) == acc
                   and t.get("run") == "running" for t in store.state["threads"].values())


def freshness(acc: str) -> int:
    if acc == engines.CLAUDE:
        return 1800
    return 300 if _active(acc) else 900


def see(engine: str, ev: Any, source: str = "stream") -> int:
    """A line of a run's stream: its usage windows are kept. The number of windows read."""
    try:
        got = samples(ev)
    except Exception:          # a line of a shape nobody expected never breaks the run that wrote it
        return 0
    if got:
        with store.lock:
            record(engine, got, source)
    return len(got)


def codex_session(path: str) -> list[dict[str, Any]]:
    """The windows of the last token_count in a Codex session file; [] when it has none."""
    last: list[dict[str, Any]] = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"token_count"' not in line or "rate_limits" not in line:
                    continue
                try:
                    got = samples(json.loads(line))
                except ValueError:
                    continue
                last = got or last
    except OSError:
        return []
    return last


# ---- judging ---------------------------------------------------------------------------------------------------------

def windows(engine: str, now: float | None = None) -> dict[str, dict[str, Any]]:
    """The account's windows that still count (their reset hasn't passed). Under the lock."""
    now = time.time() if now is None else now
    acc = continuity.account(engine)
    box = _readings(acc)
    max_age = freshness(acc) if box else 0
    live: dict[str, dict[str, Any]] = {}
    for name, w in box.items():
        if not isinstance(w, dict):
            continue
        r = continuity._secs(str(w.get("resets") or ""))
        if r and now >= r + MARGIN_SECS:
            continue                               # the window reset: what it said is over
        age = now - continuity._secs(str(w.get("at", "")))
        stale = age > max_age
        item = dict(w, stale=stale, confidence="stale" if stale else "measured")
        if stale:
            item.pop("pctPerHour", None)
            item.pop("estMinutesToRed", None)
            # Usage cannot fall before a reset: the reading still bounds it until then, or between refreshes.
            item["held"] = bool(r) or age <= HOLD_SECS
        live[str(name)] = item
    return live


def _readings(account: str) -> dict[str, dict[str, Any]]:
    return (store.state.get("quota") or {}).get(account) or {}


def _window_rank(w: dict[str, Any], yellow: float, red: float) -> int:
    used = _num(w.get("used"))
    status = w.get("status")
    if status == "rejected" or (used is not None and used >= red):
        return 2
    return int(status == "allowed_warning" or (used is not None and used >= yellow))


def _level(account: str, current: dict[str, dict[str, Any]], y: float, r: float, *, hold: bool = False) -> str:
    worst = 0
    for w in current.values():
        lv = _window_rank(w, y, r)
        if w.get("stale"):
            if account == engines.CLAUDE:
                lv = min(lv, 1) if w.get("resets") else 0
            elif not (hold and w.get("held")):
                lv = 0
        worst = max(worst, lv)
    return LEVELS[worst]


def level(engine: str, now: float | None = None, *, hold: bool = False) -> str:
    """green, yellow or red for the engine's account, from its most used window. A Red handover needs a fresh reading;
    with `hold` (routing, the quota view) a stale Codex, Antigravity or OpenRouter reading keeps its level while held."""
    return _level(continuity.account(engine), windows(engine, now), *thresholds(), hold=hold)


def rank(engine: str, now: float | None = None) -> int:
    lv = LEVELS.index(level(engine, now, hold=True))
    return 3 if continuity.is_out(engine, continuity._stamp(now) if now is not None else None) else lv


def _reset_facts(account: str, now: float, settings: dict[str, Any], current: dict[str, dict[str, Any]],
                 level_: str) -> dict[str, Any]:
    """Reset timing and spare allowance of an account. `unusedPct` is the smallest headroom among its fresh measured
    windows; `fullResetHours` is when the last of its windows resets (its reported reset, else the time by which every
    calendar entry has reset). Spare quota only expires when all of it resets soon, so `burnSoon` needs a fresh
    measurement of every window that still counts: a short rolling window can neither stand in for nor hide a weekly
    one."""
    live = reset_schedule.reported_resets(_readings(account))
    reset = reset_schedule.next_expected_reset(account, now, settings=settings, live=live)
    calendar = reset_schedule.last_scheduled(account, now, settings=settings, live=live)
    used: float | None = None
    last, estimated, measured = 0.0, False, True
    for row in current.values():
        value = _num(row.get("used"))
        stamp = _epoch(row.get("resets"))
        if stamp and stamp <= now:
            last, measured = math.inf, False   # resetting right now: its next period is not known yet
            continue
        if row.get("stale") or value is None:
            measured = False
        else:
            used = value if used is None else max(used, value)
        until = stamp or calendar or math.inf
        if until > last:
            last, estimated = until, not stamp
    unused = 100 - used if used is not None else None
    full = (last - now) / 3600 if current and math.isfinite(last) else None
    burn = (account not in continuity.PAID_LAST and level_ == "green" and measured and unused is not None
            and unused >= 25 and full is not None and 0 < full <= reset_schedule.burn_hours(settings))
    return {"nextExpectedReset": reset.stamp, "resetSource": reset.source, "hoursToReset": reset.hours,
            "unusedPct": unused, "fullResetHours": full,
            "fullResetSource": "none" if full is None else "schedule" if estimated else "live", "burnSoon": burn}


def _burn_time(engine: str, now: float, settings: dict[str, Any]) -> float:
    with store.lock:
        facts = _reset_facts(continuity.account(engine), now, settings, windows(engine, now), "green")
    return float(facts["fullResetHours"]) if facts["burnSoon"] else math.inf


def route(engine: str, kind: str = "work", t: Thread | None = None, tid: str = "", *, remote: bool = False) -> str:
    """Keep the greenest eligible engine in the configured order, optionally preferring a Green account about to reset."""
    if not on() or not engine:
        return engine
    settings = continuity.settings()
    prefer_burn = settings.get("prefer_expiring_quota") is True
    now = time.time()
    mine = rank(engine, now)
    if mine == 0 and not prefer_burn:
        return engine
    o = continuity.order(kind)
    if engine not in o:
        return engine
    at = o.index(engine)
    ro = agents.read_only(t) if t is not None else False
    best, best_rank = engine, mine
    best_burn = _burn_time(engine, now, settings) if prefer_burn and mine == 0 else math.inf
    for e in continuity.paid_last(o[at + 1:] + o[:at]):
        if e == engine or continuity.account(e) == continuity.account(engine):
            continue
        if ro and e not in continuity.READ_ONLY_ENGINES:
            continue
        if (not cloud.available(e) if remote else agents.engine_missing(e)) or continuity.over_cap(e, tid):
            continue
        if t is not None and continuity.model_unavailable(e, continuity.model_for(e, t)):
            continue
        r = rank(e, now)
        if r < best_rank:
            best, best_rank = e, r
            if r == 0 and not prefer_burn:
                break
        if r == 0 and prefer_burn:
            burn = _burn_time(e, now, settings)
            if burn < best_burn:
                best, best_burn = e, burn
    return best


def prefer(candidates: list[str]) -> list[str]:
    """Review candidates without the Yellow and Red ones while a greener one is among them (their order kept)."""
    if not on() or not candidates:
        return candidates
    ranks = {e: rank(e) for e in candidates}
    least = min(ranks.values())
    return [e for e in candidates if ranks[e] == least]


WIP_SUBJECT = "wip: hand-over to {new}"
WIP_PUSH = ("(board: this subscription is close to its usage limit, so the thread moves to {new} after this turn. "
            "Before anything else, save the work for {new} in exactly one commit and push it: git add -A, then "
            "git commit --allow-empty with the subject line \"" + WIP_SUBJECT + "\" and, as its body, a short hand-over "
            "note for {new} (done, left, next, half-finished), ending with a separate trailer line "
            '"Board-Handover: {token}". Then git push origin '
            "HEAD:{branch}. The board checks that commit on origin before {new} starts; without it the thread stays here. "
            "Do no other work in this turn. Reply with a line WIP-SHA: followed by a space and the full git rev-parse HEAD hash.)")
NOTE_MAX = 2000                       # characters of the session's hand-over note carried into the next engine's note


def _successor(tid: str, t: Thread, old: str, *, cloud_only: bool,
               available_cloud: frozenset[str] | set[str] | None) -> str:
    """The next engine of the owner's order after `old` that is not Red, not out, within its cost cap and able to run
    the thread here (a cloud thread: a subscription cloud provider that is available). '' when none is."""
    o = continuity.order(continuity.kind_of(tid, t))
    if old not in o:
        return ""
    at = o.index(old)
    ro = agents.read_only(t)
    for e in continuity.paid_last(o[at + 1:] + o[:at]):
        if continuity.account(e) == continuity.account(old) or continuity.is_out(e) or level(e, hold=True) == "red":
            continue
        if ro and e not in continuity.READ_ONLY_ENGINES:
            continue
        if continuity.over_cap(e, tid):
            continue
        if cloud_only:
            if e not in cloud.PROVIDERS:
                continue                           # a cloud thread never moves onto paid/metered pi or the PC
            if not ((e in available_cloud) if available_cloud is not None else cloud.available(e)):
                continue
        elif agents.engine_missing(e) or continuity.model_unavailable(e, continuity.model_for(e, t)):
            continue
        return e
    return ""


def _session_branch(tid: str, t: Thread) -> str:
    """The branch a cloud session's work is on: a confirmed push or PR head (continuity._cloud_branch), else the newest
    branch the thread's own commands made (a cloud runner reports no exit status, so its pushes are never confirmed)."""
    return continuity._cloud_branch(tid, t) or next(
        (b for b in ownbranches.newest(tid) if not continuity.PROTECTED.match(b)), "")


def _window_facts(old: str) -> tuple[float, str]:
    live = windows(old).values()
    used = max((_num(w.get("used")) or 0.0 for w in live), default=0.0)
    resets = min((str(w.get("resets") or "") for w in live if w.get("resets")), default="")
    return used, resets


def verify_wip(tid: str, t: Thread, answer: str) -> dict[str, Any]:
    """The proof a cloud session's hand-over push landed, read from origin itself (the cloud runner reports no exit
    status, so the session's word is not enough): the branch is fetched in the thread's folder and its tip must be the
    hand-over commit (subject WIP_SUBJECT) with a note in its body. {"sha", "subject", "note", "branch"}, or
    {"error"} when it isn't there. Never under the lock: it runs git against the remote."""
    raw = t.get("redHandover")
    pending: dict[str, Any] = raw if isinstance(raw, dict) else {}
    branch = str(pending.get("branch") or "")
    new = str(pending.get("to") or "")
    cwd = str(t.get("cwd") or "")
    if not branch or not cwd or not new:
        return {"error": "no branch or folder to check the hand-over commit in"}

    def git(*args: str) -> tuple[int, str]:
        try:
            r = subprocess.run(["git", *config.GIT_SAFE, "-C", cwd, *args], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=90)
        except (OSError, subprocess.TimeoutExpired) as e:
            return 1, type(e).__name__
        return r.returncode, (r.stdout if r.returncode == 0 else r.stderr).strip()

    token = pending.get("token")
    hashes = re.findall(r"(?m)^WIP-SHA: ([0-9a-f]{40}|[0-9a-f]{64})[ \t]*$", answer)
    if not token or len(hashes) != 1:
        return {"error": "missing or ambiguous hand-over revision", "branch": branch}
    expected = hashes[0]
    ref = f"refs/heads/{branch}"
    rc, out = git("fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "origin", ref)
    if rc:
        return {"error": f"git fetch origin {branch} failed: {out[:200]}", "branch": branch}
    # FETCH_HEAD is shared by concurrent fetches. Read the immutable object and check this exact remote ref.
    rc, out = git("ls-remote", "--refs", "origin", ref)
    if rc or out != f"{expected}\t{ref}":
        return {"error": "origin does not point to this turn's hand-over revision", "branch": branch}
    rc, out = git("log", "-1", "--format=%H%x00%s%x00%b", expected)
    if rc or out.count("\0") < 2:
        return {"error": f"no commit on origin/{branch}", "branch": branch}
    sha, subject, body = out.split("\0", 2)
    if subject.strip() != WIP_SUBJECT.format(new=new):
        return {"error": f"the tip of origin/{branch} is not the hand-over commit ({subject.strip()[:80]!r})",
                "branch": branch, "sha": sha}
    note, _, trailer = body.strip().rpartition("\n")
    if sha != expected or trailer != f"Board-Handover: {token}":
        return {"error": "hand-over commit belongs to another turn", "branch": branch}
    if not note.strip():
        return {"error": f"the hand-over commit {sha[:12]} on origin/{branch} carries no note", "branch": branch, "sha": sha}
    return {"sha": sha, "subject": subject.strip(), "token": token, "note": note.strip()[:NOTE_MAX], "branch": branch}


def _still_current(tid: str, t: Thread, snapshot: Thread) -> bool:
    keys = ("runId", "run", "cloud", "cloudProvider", "cloudSid", "engine", "cwd", "status", "mode", "hold",
            "held", "adoptedPr", "redHandover", "movedFrom")
    return (store.state["threads"].get(tid) is t and tid not in store.procs
            and all(t.get(k) == snapshot.get(k) for k in keys))


def finish_turn(tid: str, t: Thread, msg: dict[str, Any], run: str, *,
                available_cloud: frozenset[str] | None, wip_proof: dict[str, Any] | None) -> None:
    """Persist the answered turn before allowing a Red transition. Called with store.lock."""
    source = cloud.provider(t) if t.get("cloud") else str(t.get("engine") or engines.CLAUDE)
    if not t.get("redHandover") and (not on() or level(source) != "red"):
        return
    snapshot = dict(t)
    saved = False
    store.lock.release()
    try:
        # record_turn may have failed, or the transcript could belong to an earlier turn.
        rows = continuity.transcript(tid, 1)
        if rows and rows[0].get("run") == run and rows[0].get("state") == "answered":
            with continuity.transcript_file(tid).open("r+b") as transcript:
                os.fsync(transcript.fileno())
            for _ in range(2):  # another writer may supersede a snapshot before placement
                store.flush(cache=False)
                with store.lock:
                    if store.is_committed_finished(msg):
                        saved = True
                        break
        if saved and snapshot.get("redHandover"):
            # Git verification and durable writes can outlive a provider availability check.
            available_cloud = cloud.available_providers()
    except Exception:
        saved = False
    finally:
        store.lock.acquire()
    if not _still_current(tid, t, snapshot) or msg.get("state") != "answered":
        return
    if not saved or store.has_save_problem() or not store.is_committed_finished(msg):
        store.log_decision({"thread": tid, "decision": "red-handover-unverified", "from": source,
                            "source": "rule", "reason": "answered turn or transcript not durably saved"})
        return
    red_handover(tid, t, str(msg.get("id") or ""), available_cloud=available_cloud, wip_proof=wip_proof)


def red_handover(tid: str, t: Thread, msg_id: str = "", *,
                 available_cloud: frozenset[str] | set[str] | None = None,
                 wip_proof: dict[str, Any] | None = None) -> str:
    """The run just answered and the thread's engine is Red: before the account hits the wall, the thread moves to
    the next engine of the owner's order that is not Red, with its work in progress kept and a hand-over note for its
    next message. Returns the new engine ('' when it stays). Under the lock; callers pass pre-probed
    `available_cloud` for cloud threads.

    Local thread: the work in progress is committed on its own branch (continuity.wip_commit) and the thread moves now.
    Cloud thread (section 7, phase 4: one guarded hand-over push turn): its work lives in the remote session, so the
    board first asks that same session, in one turn, to commit and push it (WIP_PUSH, first in line); when that turn
    ends the session is left and the next message starts a fresh session on the successor provider, on the pushed
    branch. The thread keeps its one slot all along: nothing waits and no run is added."""
    pending = t.get("redHandover")
    if isinstance(pending, dict) and t.get("cloud"):
        if pending.get("msg") == msg_id or not any(
                m.get("id") == pending.get("msg") and m.get("state") in ("queued", "running", "steering")
                for m in store.state["messages"]):
            return _cloud_switch(tid, t, pending, msg_id, wip_proof or {}, available_cloud)
        return ""
    if not on() or agents.read_only(t) or t.get("hold") or t.get("held") or t.get("adoptedPr") or t.get("status") == "done":
        return ""
    from_cloud = bool(t.get("cloud"))
    old = cloud.provider(t) if from_cloud else str(t.get("engine") or engines.CLAUDE)
    if level(old) != "red":
        return ""
    new = _successor(tid, t, old, cloud_only=from_cloud, available_cloud=available_cloud)
    if not new:
        return ""
    used, resets = _window_facts(old)
    if from_cloud:
        branch = _session_branch(tid, t) or f"wip/{tid.lower()}-handover"   # always one the board can check
        from . import policy
        commands = ("git add -A", "git commit --allow-empty -m wip", f"git push origin HEAD:{branch}")
        if any(policy.command_verdict(cmd, t.get("cwd", ""), own_branches=ownbranches.of(tid)).action
               not in ("allow", "none", "pass") for cmd in commands):
            return ""
        token = uuid.uuid4().hex
        push = {"id": uuid.uuid4().hex[:10], "thread": tid, "at": store.now(), "state": "queued", "now": True,
                "principal": "board", "redHandover": True,
                "text": WIP_PUSH.format(new=new, branch=branch, token=token)}
        store.state["messages"].append(push)
        t["redHandover"] = {"token": token, "from": old, "to": new, "msg": push["id"], "at": store.now(), "after": msg_id,
                            "used": round(used, 1), "resets": resets, **({"branch": branch} if branch else {})}
        t["now"] = f"{old} near its limit: its session pushes its work, then {new} takes over"
        store.log_decision({"thread": tid, "decision": "red-handover-push", "from": old, "to": new, "source": "rule",
                            "used": round(used, 1), "resets": resets, "cloud": True, "msg": push["id"],
                            **({"branch": branch} if branch else {}),
                            "reason": f"{old} is at {used:.0f}% of a usage window: its cloud session commits and pushes "
                                      f"its work in one turn, then {new} takes the thread"})
        return ""
    why = "usage near its limit (Red)"
    snapshot = dict(t)
    store.lock.release()
    try:
        wip = continuity.red_wip(tid, snapshot, why)
    finally:
        store.lock.acquire()
    if not _still_current(tid, t, snapshot):
        return ""
    if wip is None:
        store.log_decision({"thread": tid, "decision": "red-handover-unverified", "from": old, "to": new,
                            "source": "rule", "reason": "local work could not be saved, keeping the current session"})
        return ""
    t.pop(continuity.SIDS.get(new, ""), None)
    continuity.keep_named(t)
    t["engine"], t["model"] = new, ("" if new == continuity.CODEX_NAME else continuity.model_for(new, t))
    t["handoverNote"] = continuity.handover_note(tid, t, old, new, why, wip)
    moved = {"from": old, "to": new, "why": why, "kind": "red", "until": resets, "at": store.now(),
             "msg": msg_id, **({"wip": wip} if wip else {})}
    t.setdefault("failovers", []).append(moved)
    t["movedFrom"] = moved
    t["now"] = continuity.row_note(t)
    store.log_decision({"thread": tid, "decision": "red-handover", "from": old, "to": new, "source": "rule",
                        "used": round(used, 1), "resets": resets, **({"wip": wip} if wip else {}),
                        "reason": f"{old} is at {used:.0f}% of a usage window; {new} takes the thread at this turn "
                                  "boundary, before the account hits its limit"})
    return new


def _cloud_switch(tid: str, t: Thread, pending: dict[str, Any], msg_id: str, proof: dict[str, Any],
                  available_cloud: frozenset[str] | set[str] | None) -> str:
    """The hand-over push turn ended: when origin holds the hand-over commit (verify_wip's proof), the thread leaves
    its cloud session for the successor provider, on that branch, and the successor's note quotes the commit and the
    session's own note. Without the proof the thread stays on its session: nothing it did is left behind. Under the
    lock."""
    t.pop("redHandover", None)
    old, new = str(pending.get("from") or cloud.provider(t)), str(pending.get("to") or "")
    if not new or new == old or new not in cloud.PROVIDERS:
        return ""
    if (not proof.get("sha") or proof.get("error") or not pending.get("token")
            or proof.get("token") != pending["token"] or pending.get("msg") != msg_id):
        t["now"] = f"{old} near its limit: its hand-over commit is not on origin, so it stays on its session"
        store.log_decision({"thread": tid, "decision": "red-handover-unverified", "from": old, "to": new,
                            "source": "rule", "cloud": True, "branch": str(pending.get("branch") or ""),
                            "reason": str(proof.get("error") or "no proof of the hand-over commit")
                                      + f"; the thread stays on its {old} session instead of leaving work behind"})
        return ""
    # The verified commit names a specific destination. Never redirect it to a different one.
    if (not on() or agents.read_only(t) or t.get("hold") or t.get("held") or t.get("adoptedPr")
            or t.get("status") == "done" or cloud.provider(t) != old or level(old) != "red"
            or _successor(tid, t, old, cloud_only=True, available_cloud=available_cloud) != new):
        t["now"] = f"Hand-over to {new} no longer eligible, staying on {old}"
        store.log_decision({"thread": tid, "decision": "red-handover-cancelled", "from": old, "to": new,
                            "source": "rule", "cloud": True, "reason": t["now"], "sha": proof["sha"]})
        return ""
    why = "usage near its limit (Red)"
    branch = str(proof.get("branch") or pending.get("branch") or "")
    continuity.keep_named(t)
    for k in cloud.KEYS:
        t.pop(k, None)
    t.update(cloud=True, cloudProvider=new)
    t.pop(continuity.SIDS.get(new, ""), None)
    t["model"] = continuity._cloud_default_model(tid, t, new)
    t["run"] = "idle"
    wip = str(proof["sha"])
    t["handoverNote"] = (continuity.handover_note(tid, t, old, new, why, wip, branch, from_cloud=True, to_cloud=True)
                         + f"\n(board: checked on origin before you started: {branch} is at {wip[:12]}, the hand-over "
                           f"commit \"{proof.get('subject')}\". The {old} session's own hand-over note:\n"
                         + str(proof.get("note") or "") + "\n)")
    moved = {"from": old, "to": new, "why": why, "kind": "red", "until": str(pending.get("resets") or ""),
             "at": store.now(), "msg": msg_id, "cloud": True, **({"branch": branch} if branch else {}),
             **({"wip": wip} if wip else {})}
    t.setdefault("failovers", []).append(moved)
    t["movedFrom"] = moved
    t["now"] = continuity.row_note(t)
    store.log_decision({"thread": tid, "decision": "red-handover", "from": old, "to": new, "source": "rule",
                        "cloud": True, "used": pending.get("used"), "resets": pending.get("resets"),
                        **({"branch": branch} if branch else {}), **({"wip": wip} if wip else {}),
                        "reason": f"origin/{branch} holds {old}'s hand-over commit {wip[:12]} with its note"
                                  + f"; {new} takes the thread in a fresh session at this turn boundary"})
    return new


def probe_codex() -> list[dict[str, Any]]:
    """One bounded app-server query. Never send a turn or read authentication files."""
    exe = agents.find_codex()
    if not exe or exe.lower().endswith((".cmd", ".bat")):
        return []
    with tempfile.TemporaryDirectory() as cwd, subprocess.Popen(
            [exe, "app-server"], cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8") as proc:
        if not proc.stdin or not proc.stdout:
            proc.kill()
            return []
        timer = threading.Timer(12, proc.kill)
        timer.start()
        try:
            for i, method in enumerate(("initialize", "initialized", "account/rateLimits/read")):
                req: dict[str, Any] = {"method": method, "params": {}}
                if not i:
                    req["params"] = {"clientInfo": {"name": "board", "version": "1"}}
                if i != 1:
                    req["id"] = i
                print(json.dumps(req), file=proc.stdin, flush=True)
                if i != 1:
                    for line in proc.stdout:
                        msg = json.loads(line)
                        if msg.get("id") == i:
                            if i == 2:
                                return samples(msg)
                            break
        finally:
            timer.cancel()
            # Let the server exit on EOF before killing its Windows launcher.
            try:
                proc.stdin.close()
            except BrokenPipeError:
                pass
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
    return []


def probe_agy() -> list[dict[str, Any]]:
    exe = config.agy_command()
    if not exe or exe.lower().endswith((".cmd", ".bat")):
        return []
    with tempfile.TemporaryDirectory() as cwd:
        result = subprocess.run([exe, "usage", "--json"], cwd=cwd, capture_output=True, timeout=12, check=True)
    return agy_samples(json.loads(result.stdout))


def agy_samples(data: Any) -> list[dict[str, Any]]:
    """Read usage command buckets, keeping groups with the same window distinct."""
    if isinstance(data, dict):
        if data.get("status", "SUCCESS") != "SUCCESS":
            return []
        command = data.get("command", {})
        if isinstance(command, dict):
            data = command.get("data", data)
    if isinstance(data, dict) and isinstance(data.get("groups"), list):
        buckets = []
        for group in data["groups"]:
            if not isinstance(group, dict) or group.get("disabled") or not isinstance(group.get("buckets"), list):
                continue
            for bucket in group["buckets"]:
                if isinstance(bucket, dict) and not bucket.get("disabled"):
                    key = bucket.get("id")
                    if not key and group.get("name") and bucket.get("window"):
                        key = f"{group['name']}:{bucket['window']}"
                    if key:
                        buckets.append(dict(bucket, name=key))
        data = buckets
    rows = data.get("quotas", data.get("limits", [])) if isinstance(data, dict) else data
    if isinstance(rows, dict):
        rows = [dict(v, name=k) for k, v in rows.items() if isinstance(v, dict)]
    got = []
    if not isinstance(rows, list):
        return []
    for row in rows:
        if not isinstance(row, dict):
            continue
        fraction = _num(row.get("remaining_fraction", row.get("remainingFraction")))
        name = row.get("name") or row.get("model_group") or row.get("modelGroup")
        if fraction is None and _num(row.get("remaining_percent")) is not None:
            fraction = float(row["remaining_percent"]) / 100
        if fraction is not None and 0 <= fraction <= 1 and name:
            got.append({"window": str(name)[:100], "used": round(100 * (1 - fraction), 5),
                        "resets": _epoch(row.get("reset_time") or row.get("resetTime"))})
    return got


def probe_openrouter() -> list[dict[str, Any]]:
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key or continuity.settings().get("probe_openrouter") is not True:
        return []
    req = urllib.request.Request("https://openrouter.ai/api/v1/key")
    req.add_unredirected_header("Authorization", "Bearer " + key)
    with urllib.request.urlopen(req, timeout=10) as response:  # noqa: S310 - fixed HTTPS endpoint
        data = json.loads(response.read(262144))["data"]
    limit, left = _num(data.get("limit")), _num(data.get("limit_remaining"))
    if limit is None or limit <= 0 or left is None:
        return []
    return [{"window": "openrouter", "used": 100 * (1 - max(0, left) / limit), "basis": "metered_usd_confirmed",
             "remainingUsd": left, "limitUsd": limit, "resets": _epoch(data.get("limit_reset"))}]


def probe_claude() -> list[dict[str, Any]]:
    """One read-only turn in an empty folder, collecting only its reported quota windows."""
    from . import usage
    from .engines.claude import ENGINE

    if ENGINE.missing():
        raise ValueError("Claude is unavailable")
    model = agents.claude_spelled(config.per_kind("models", "summary", "")) or "claude-haiku-5-5"
    args = ENGINE.summary_args(config.claude_in(model), "low")
    args[args.index("--output-format") + 1] = "stream-json"
    args.append("--verbose")
    facts = usage.facts_of(args)
    with tempfile.TemporaryDirectory() as cwd:
        call = usage.record_call("probe", facts, cwd)
        try:
            proc = subprocess.run(args, cwd=cwd, input="Reply with the single word OK.", capture_output=True,
                                  text=True, encoding="utf-8", errors="replace", timeout=20, check=True,
                                  env=config.clean_env(strip_session=True))
            report: dict[str, Any] = {}
            measured: dict[str, dict[str, Any]] = {}
            for line in proc.stdout.splitlines():
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                for row in samples(ev):
                    measured[row["window"]] = row
                if isinstance(ev, dict) and ev.get("type") == "result":
                    report = ev
            spent = usage.TokenCount(fresh=True)
            spent.see(report)
            if spent.fields().get("use"):
                usage.record_call_use("probe", facts, spent, call_id=call)
            if report.get("is_error") or report.get("subtype") != "success" or not report.get("result"):
                raise ValueError("Claude did not answer the reset check")
            if not spent.fields().get("use"):
                usage.record_call_end(call, "probe", facts, outcome="empty")
        except Exception as exc:
            usage.record_call_end(call, "probe", facts, reason=type(exc).__name__)
            raise
    return list(measured.values())


_health: dict[str, dict[str, Any]] = {}
RETRY_SECS = (60, 300, 900)   # waits after one, two, three or more failed probes in a row
REFRESH_LEAD_SECS = 120       # a watched reading is refreshed this long before it turns stale: more than one probe round


def _watched(engine: str, now: float, settings: dict[str, Any]) -> bool:
    """Whether a Codex, Antigravity or OpenRouter account must stay fresh between calm probes: it is Yellow or Red with
    a running thread (a Red handover needs a fresh reading), or, with prefer_expiring_quota, Green with all its windows
    resetting within burn_before_reset_hours (burnSoon needs fresh readings). Under the lock."""
    acc = continuity.account(engine)
    current = windows(engine, now)
    lv = _level(acc, current, *thresholds(), hold=True)
    if lv != "green":
        return _active(acc)
    if settings.get("prefer_expiring_quota") is not True:
        return False
    full = _reset_facts(acc, now, settings, current, lv)["fullResetHours"]
    return full is not None and 0 < full <= reset_schedule.burn_hours(settings)


def _cadence(engine: str, now: float, settings: dict[str, Any], health: dict[str, Any]) -> tuple[bool, bool, float]:
    """(near a reset, watched, seconds from the last probe to the next one): probe_minutes after a probe that worked, a
    minute for a watched account, the retry wait after failures (idle Claude, a paid turn, always waits probe_minutes),
    and at most reset_probe_minutes inside a reset window. Worked out again on every tick, so a reset window that opens
    during a long wait shortens it. Under the lock."""
    live = reset_schedule.reported_resets(_readings(continuity.account(engine)))
    near = reset_schedule.in_reset_window(engine, now, settings=settings, live=live)
    watch = engine != engines.CLAUDE and _watched(engine, now, settings)
    failures = int(health.get("consecutiveFailures") or 0)
    wait: float
    if failures and engine != engines.CLAUDE:
        wait = RETRY_SECS[min(failures, len(RETRY_SECS)) - 1]
    elif watch:
        wait = RETRY_SECS[0]
    else:
        wait = (reset_schedule.probe_minutes(settings) or reset_schedule.PROBE_MINUTES) * 60
    return near, watch, min(wait, reset_schedule.near_probe_minutes(settings) * 60) if near else wait


def tick(now: float | None = None) -> None:
    """Single flight via orch.dispatch_watches. Never perform I/O under store.lock.

    Away from resets, Codex, Antigravity and OpenRouter are read at most every probe_minutes and only while no fresh
    reading exists; a stale Yellow or Red reading keeps its level for routing meanwhile (windows(), HOLD_SECS). Watched
    accounts (_watched) are refreshed just before their readings turn stale instead. Inside a reset window they are read
    every reset_probe_minutes. Idle Claude is checked only for passed Yellow/Red windows or around a scheduled reset.
    Failed probes wait one, five, then fifteen minutes (_cadence)."""
    settings = continuity.settings()
    if not on() or settings.get("quota_probes") is False:
        return
    near_every = reset_schedule.near_probe_minutes(settings)
    for engine, probe in ((engines.CLAUDE, probe_claude), (engines.CODEX, probe_codex),
                          (engines.ANTIGRAVITY, probe_agy), (engines.PI, probe_openrouter)):
        if engine == engines.PI and settings.get("probe_openrouter") is not True:
            continue
        now_s = time.time() if now is None else now
        with store.lock:
            before = dict(_readings(engine))
            live = reset_schedule.reported_resets(before)
            last = _health.get(engine, {})
            near, watch, wait = _cadence(engine, now_s, settings, last)
            since = now_s - last["lastProbeAt"] if "lastProbeAt" in last else math.inf
            if since < wait:
                continue
            expired = {}
            if engine == engines.CLAUDE:
                if (settings.get("probe_claude") is False or _active(engine)
                        or continuity.is_out(engine, continuity._stamp(now_s))):
                    continue
                y, r = thresholds()
                expired = {name: row for name, row in before.items() if isinstance(row, dict)
                           and 0 < _epoch(row.get("resets")) <= now_s and _window_rank(row, y, r)}
                if not expired and not reset_schedule.in_reset_window(engine, now_s, settings=settings, live=live, include_live=False):
                    continue
            else:
                current = windows(engine, now_s + (REFRESH_LEAD_SECS if watch else 0))
                fresh = bool(current) and all(not row["stale"] for row in current.values())
                if fresh and not (near and since >= near_every * 60):
                    continue                       # fresh readings: nothing to read yet
            attempt = {"lastProbeAt": now_s}
            _health[engine] = {**last, **attempt}
        try:
            got = probe()
            if not got and engine != engines.CLAUDE:
                raise ValueError("no usage windows")
            with store.lock:
                latest = _readings(engine)
                # Passive telemetry recorded during a probe takes precedence for that window.
                measured = [row for row in got if latest.get(row["window"]) is before.get(row["window"])]
                retired = [name for name, row in expired.items() if latest.get(name) is row]
                for name in retired:
                    del latest[name]
                record(engine, measured, "probe")
                _health[engine] = {**attempt, "consecutiveFailures": 0}
            if measured or retired:
                store.save_and_push()
        except Exception as exc:
            with store.lock:
                _health[engine] = {**attempt, "lastError": type(exc).__name__,
                                   "consecutiveFailures": last.get("consecutiveFailures", 0) + 1}


def view() -> dict[str, Any]:
    """GET /api/quota: per account, its level and the windows that still count."""
    settings = continuity.settings()
    y, r = thresholds()
    now = time.time()
    stamp = continuity._stamp(now)
    with store.lock:
        accs = set(store.state.get("quota") or {}) | set(store.state.get("accounts") or {}) | reset_schedule.accounts(settings)
        out = {}
        for account in sorted(accs):
            current = windows(account, now)
            lv = "out" if continuity.is_out(account, stamp) else _level(account, current, y, r, hold=True)
            out[account] = {"level": lv, "windows": current, **_reset_facts(account, now, settings, current, lv)}
        # retryAt: the earliest next probe as of now; a reset window that opened since the last attempt shortens it.
        health = {engine: dict(h, retryAt=h["lastProbeAt"] + _cadence(engine, now, settings, h)[2])
                  if "lastProbeAt" in h else dict(h) for engine, h in _health.items()}
    return {"yellow": y, "red": r, "enforce": on(), "accounts": out, "probes": health}


def note() -> str:
    """For ORCH's notes: quota warnings and accounts with spare allowance close to a reset."""
    parts: list[str] = []
    quota = view()
    warnings = False
    for a, info in quota["accounts"].items():
        lv = info["level"]
        if lv == "green":
            if info["burnSoon"]:
                reset = "scheduled reset" if info["fullResetSource"] == "schedule" else "reported reset"
                parts.append(f"{a} green with {info['unusedPct']:.0f}% unused ({reset} in {info['fullResetHours']:.1f}h)")
            continue
        warnings = True
        if lv == "out":
            parts.append(f"{a} out until {continuity.back_at(a)}")
            continue
        current: dict[str, dict[str, Any]] = info["windows"]
        name, w = max(current.items(), key=lambda kv: _num(kv[1].get("used")) or 0.0)
        used = _num(w.get("used"))
        parts.append(f"{a} {lv}" + (f" ({used:.0f}% of {name}" if used is not None else f" ({name}")
                     + (f", resets {w['resets']})" if w.get("resets") else ")"))
    if not parts:
        return ""
    if not quota["enforce"]:
        parts.append("continuity routing is off")
    elif warnings:
        parts.append("new threads and reviews go to the next engine of the order; threads on a Red engine move at their next turn boundary")
    return "\n(board: subscription usage: " + "; ".join(parts) + ".)"
