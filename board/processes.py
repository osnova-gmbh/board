"""Processes: recurring threads that run the same route on a schedule, like a train line that runs the same stations
every day with fresh passengers. A process keeps ONE thread for good (its id is stored with the process); every run
(scheduled, or "run now") refreshes that thread in place: a new answered message with the run's summary, the thread
back under "needs you", and its button. Nothing runs an agent: a process's handler computes its result itself.

A button may carry a deep link ("deep_link": "#app/<app>/<tab>"): the page opens that app and tab instead of sending
a reply (static/board.js, openDeepLink); the click also acks the run (POST /api/processes/<id>/ack), which settles the
thread into done until the next run reopens it.

The first built-in process is the morning report (id "morning-report"): daily at the report's hour (the setting
morning_report_hour, 08:00 local by default) it refreshes the multi-layer morning report (board/morning_report.py),
puts a one-line summary on its thread and offers "view report" -> #app/stats/morning-report, the report inline in the
stats canvas.

Definitions, the last runs and the latest snapshot per process live in <data>/processes.json. The watch (tick) runs
from the orchestrator's events loop (orch.WATCHES); a slot runs at most once, and a board that was down over several
slots runs once to catch up, not once per missed slot."""
from __future__ import annotations

import datetime
import json
import os
import re
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any

from . import config, store

FILE_NAME = "processes.json"
RUNS_KEPT = 60
ADAPTATIONS_KEPT = 50
RETRY_S = 15 * 60            # a failed scheduled run is tried again after 15 min, then 30, then 60 (MAX_RETRIES)
MAX_RETRIES = 3
MORNING = "morning-report"
MORNING_LINK = "#app/stats/morning-report"
DEEP_LINK = re.compile(r"^#app/[a-z0-9][a-z0-9-]{0,39}(?:/[a-z0-9][a-z0-9-]{0,59})?$")
PROCESS_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
DAILY = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
TIMEZONES = ("utc", "local")
_lock = threading.RLock()          # processes.json and every run: one at a time (never held with store.lock awaited)


class ProcessError(ValueError):
    """A bad definition or request: its text is the reason shown to the caller."""


# ---- schedules -------------------------------------------------------------------------------------------------

def _field(spec: str, lo: int, hi: int) -> frozenset[int]:
    out: set[int] = set()
    for part in spec.split(","):
        step = 1
        if "/" in part:
            part, s = part.split("/", 1)
            if not s.isdigit() or int(s) < 1:
                raise ProcessError(f"bad cron step: {s!r}")
            step = int(s)
        if part == "*":
            a, b = lo, hi
        elif "-" in part:
            x, y = part.split("-", 1)
            if not (x.isdigit() and y.isdigit()):
                raise ProcessError(f"bad cron range: {part!r}")
            a, b = int(x), int(y)
        elif part.isdigit():
            a = b = int(part)
            if step > 1:
                b = hi
        else:
            raise ProcessError(f"bad cron field: {part!r}")
        if a < lo or b > hi or a > b:
            raise ProcessError(f"cron value out of range {lo}-{hi}: {part!r}")
        out.update(range(a, b + 1, step))
    return frozenset(out)


def parse_cron(expr: str) -> tuple[frozenset[int], ...]:
    """A five-field cron expression (minute hour day-of-month month day-of-week; 0 or 7 is Sunday)."""
    parts = str(expr or "").split()
    if len(parts) != 5:
        raise ProcessError("a cron expression has five fields: minute hour day month weekday")
    minute, hour, dom, month, dow = (_field(p, lo, hi) for p, (lo, hi) in
                                     zip(parts, ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7)), strict=True))
    return minute, hour, dom, month, frozenset(d % 7 for d in dow)


def _cron_next(expr: str, after: datetime.datetime) -> datetime.datetime:
    minute, hour, dom, month, dow = parse_cron(expr)
    dom_any, dow_any = expr.split()[2] == "*", expr.split()[4] == "*"
    t = after.replace(second=0, microsecond=0) + datetime.timedelta(minutes=1)
    limit = t + datetime.timedelta(days=366 * 5)
    while t < limit:
        wd = (t.weekday() + 1) % 7           # cron: Sunday 0
        day_ok = (t.day in dom and wd in dow) if (dom_any or dow_any) else (t.day in dom or wd in dow)
        if t.month not in month or not day_ok:
            t = (t + datetime.timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if t.hour not in hour:
            t = (t + datetime.timedelta(hours=1)).replace(minute=0)
            continue
        if t.minute not in minute:
            t += datetime.timedelta(minutes=1)
            continue
        return t
    raise ProcessError(f"the cron expression {expr!r} never fires")


def _tz(schedule: dict[str, Any]) -> datetime.tzinfo:
    if schedule.get("tz") == "local":
        return datetime.datetime.now().astimezone().tzinfo or datetime.UTC
    return datetime.UTC


def check_schedule(schedule: Any) -> dict[str, Any]:
    """A clean schedule: {"daily": "HH:MM", "tz": "utc"|"local"} or {"cron": "m h dom mon dow", "tz": ...}."""
    if not isinstance(schedule, dict):
        raise ProcessError("schedule must be an object: {\"daily\": \"08:00\"} or {\"cron\": \"0 8 * * *\"}")
    tz = str(schedule.get("tz") or "utc").lower()
    if tz not in TIMEZONES:
        raise ProcessError("schedule tz is utc or local")
    daily, cron = schedule.get("daily"), schedule.get("cron")
    if bool(daily) == bool(cron):
        raise ProcessError("a schedule has exactly one of daily or cron")
    if daily:
        if not isinstance(daily, str) or not DAILY.match(daily):
            raise ProcessError("daily is a time HH:MM (24h)")
        return {"daily": daily, "tz": tz}
    if not isinstance(cron, str):
        raise ProcessError("cron is a string")
    cron = " ".join(cron.split())
    parse_cron(cron)
    return {"cron": cron, "tz": tz}


def next_run(schedule: dict[str, Any], after_s: float) -> float:
    """The first slot strictly after after_s (epoch seconds)."""
    tz = _tz(schedule)
    after = datetime.datetime.fromtimestamp(after_s, tz)
    if schedule.get("daily"):
        hh, mm = (int(x) for x in schedule["daily"].split(":"))
        at = after.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if at <= after:
            at = (at + datetime.timedelta(days=1)).replace(hour=hh, minute=mm)
        return at.timestamp()
    return _cron_next(schedule["cron"], after).timestamp()


def plain_schedule(schedule: dict[str, Any]) -> str:
    tz = "UTC" if schedule.get("tz", "utc") == "utc" else "local time"
    if schedule.get("daily"):
        return f"daily at {schedule['daily']} {tz}"
    return f"cron {schedule.get('cron')} ({tz})"


def _stamp(s: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(s))


# ---- storage ---------------------------------------------------------------------------------------------------

def _file():
    return config.DATA / FILE_NAME


def _builtin_morning(now_s: float) -> dict[str, Any]:
    from . import morning_report           # the report's own hour setting (local time), as the morning report plugin
    schedule = {"daily": f"{morning_report.report_hour():02d}:00", "tz": "local"}
    return {"id": MORNING, "routeId": route_id(MORNING), "title": "morning report", "handler": MORNING, "builtin": True,
            "enabled": True,
            "schedule": schedule, "deepLink": MORNING_LINK, "thread": "", "runs": [], "runCount": 0,
            "created": _stamp(now_s), "nextRunAt": _stamp(next_run(schedule, now_s)), "lastSlot": ""}


def _read() -> dict[str, Any]:
    try:
        data = json.loads(_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("processes", {})
    data.setdefault("snapshots", {})
    if not isinstance(data["processes"], dict):
        data["processes"] = {}
    if MORNING not in data["processes"]:
        data["processes"][MORNING] = _builtin_morning(time.time())
    for pid, p in data["processes"].items():       # a route from before routes had ids keeps its id for good
        p.setdefault("routeId", route_id(pid))
        p.setdefault("adaptations", [])
    return data


def route_id(pid: str) -> str:
    """The permanent route id of a process: R-<process id>. It never changes, whatever its title or schedule."""
    return f"R-{pid}"


def stations_of(p: dict[str, Any]) -> list[dict[str, str]]:
    """The route's ordered stations: its handler's own, then dispatch (to the route's thread) and deliver (opened)."""
    own = [{"id": sid, "label": label} for sid, label, _ in HANDLERS[p.get("handler") or MORNING]]
    return [*own, {"id": "dispatch", "label": "post the run to the route's thread"},
            {"id": "deliver", "label": "the owner opens it (deep link)"}]


def kpis(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """The route's feedback loop: how its runs went (success, duration, delivery) over the runs kept."""
    done = [r for r in runs if isinstance(r, dict)]
    ok = [r for r in done if r.get("status", "ok") == "ok"]
    acked = [r for r in ok if r.get("acked")]
    ms = [int(r["ms"]) for r in done if isinstance(r.get("ms"), int)]
    ack_s = [store.ts(r.get("ackedAt")) - store.ts(r.get("at")) for r in acked if r.get("ackedAt") and r.get("at")]
    station_ms: dict[str, list[int]] = {}
    for r in done:
        for st in r.get("stations") or []:
            if st.get("status") == "ok" and isinstance(st.get("ms"), int) and st.get("id") != "deliver":
                station_ms.setdefault(st["id"], []).append(st["ms"])
    return {"runs": len(done), "ok": len(ok), "failed": len(done) - len(ok),
            "successRate": round(len(ok) / len(done), 3) if done else None,
            "meanMs": round(sum(ms) / len(ms)) if ms else None,
            "ackRate": round(len(acked) / len(ok), 3) if ok else None,
            "meanAckS": round(sum(ack_s) / len(ack_s)) if ack_s else None,
            "stationMeanMs": {k: round(sum(v) / len(v)) for k, v in station_ms.items()},
            "lastOkAt": ok[-1]["at"] if ok else None}


def _write(data: dict[str, Any]) -> None:
    f = _file()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_name(f"{f.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, f)


def _view(p: dict[str, Any]) -> dict[str, Any]:
    runs = list(p.get("runs") or [])
    out = {k: v for k, v in p.items() if k not in ("runs", "adaptations")}
    out["schedulePlain"] = plain_schedule(p["schedule"])
    out["stations"] = stations_of(p)
    out["lastRun"] = runs[-1] if runs else None
    out["runs"] = runs[-10:]
    out["kpis"] = kpis(runs)
    out["adaptations"] = list(p.get("adaptations") or [])[-10:]
    return out


def history(pid: str) -> dict[str, Any]:
    """GET /api/processes/<id>/runs: every run kept (newest last) with its stations, and the adaptations."""
    with _lock:
        p = _read()["processes"].get(pid)
    if not p:
        raise KeyError(pid)
    return {"process": pid, "routeId": p["routeId"], "stations": stations_of(p), "runs": list(p.get("runs") or []),
            "adaptations": list(p.get("adaptations") or []), "kpis": kpis(list(p.get("runs") or []))}


def list_processes() -> list[dict[str, Any]]:
    with _lock:
        data = _read()
        if not _file().exists():
            _write(data)
    return [_view(p) for _, p in sorted(data["processes"].items())]


def get(pid: str) -> dict[str, Any]:
    with _lock:
        p = _read()["processes"].get(pid)
    if not p:
        raise KeyError(pid)
    return _view(p)


def check_deep_link(link: Any) -> str:
    """A deep link into one of the page's apps: "#app/<app>" or "#app/<app>/<tab>" (lowercase, digits, dashes)."""
    if not isinstance(link, str) or not DEEP_LINK.match(link):
        raise ProcessError("deep_link is #app/<app>/<tab> (lowercase letters, digits and dashes)")
    return link


def create(body: dict[str, Any]) -> dict[str, Any]:
    """A new process from POST /api/processes: id, title, schedule, handler (a registered one), deep_link, enabled."""
    pid = str(body.get("id") or "").strip().lower()
    if not PROCESS_ID.match(pid):
        raise ProcessError("id is lowercase letters, digits and dashes (at most 40)")
    handler = str(body.get("handler") or MORNING)
    if handler not in HANDLERS:
        raise ProcessError(f"unknown handler {handler!r}: one of {', '.join(sorted(HANDLERS))}")
    schedule = check_schedule(body.get("schedule") if "schedule" in body else {"daily": "08:00"})
    link = check_deep_link(body["deep_link"]) if body.get("deep_link") else HANDLER_LINKS.get(handler, "")
    title = " ".join(str(body.get("title") or pid.replace("-", " ")).split())[:80]
    enabled = body.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ProcessError("enabled is true or false")
    now_s = time.time()
    with _lock:
        data = _read()
        if pid in data["processes"]:
            raise FileExistsError(pid)
        data["processes"][pid] = {"id": pid, "routeId": route_id(pid), "adaptations": [], "title": title, "handler": handler, "builtin": False, "enabled": enabled,
                                  "schedule": schedule, "deepLink": link, "thread": "", "runs": [], "runCount": 0,
                                  "created": _stamp(now_s), "nextRunAt": _stamp(next_run(schedule, now_s)),
                                  "lastSlot": ""}
        _write(data)
        return _view(data["processes"][pid])


def update(pid: str, body: dict[str, Any]) -> dict[str, Any]:
    """PATCH /api/processes/<id>: title, enabled, schedule, deep_link. A new schedule moves the next run."""
    allowed = {"title", "enabled", "schedule", "deep_link"}
    extra = sorted(set(body) - allowed - {"thread"})
    if extra:
        raise ProcessError(f"cannot change {', '.join(extra)}: only {', '.join(sorted(allowed))}")
    now_s = time.time()
    with _lock:
        data = _read()
        p = data["processes"].get(pid)
        if not p:
            raise KeyError(pid)
        if "enabled" in body:
            if not isinstance(body["enabled"], bool):
                raise ProcessError("enabled is true or false")
            p["enabled"] = body["enabled"]
        if "title" in body:
            title = " ".join(str(body["title"] or "").split())[:80]
            if not title:
                raise ProcessError("title can't be empty")
            p["title"] = title
        if "deep_link" in body:
            p["deepLink"] = check_deep_link(body["deep_link"]) if body["deep_link"] else ""
        if "schedule" in body:
            p["schedule"] = check_schedule(body["schedule"])
        if "schedule" in body or ("enabled" in body and p["enabled"]):
            p["nextRunAt"] = _stamp(next_run(p["schedule"], now_s))
        _write(data)
        return _view(p)


def snapshot(pid: str = MORNING) -> dict[str, Any] | None:
    with _lock:
        return _read()["snapshots"].get(pid)


# ---- the persistent thread -------------------------------------------------------------------------------------

def _adapt(p: dict[str, Any], kind: str, why: str, run: int | None = None) -> None:
    """One live adaptation of the route, kept with it: a retry, a reused report, a thread made again."""
    p["adaptations"] = [*list(p.get("adaptations") or []),
                        {"at": store.now(), "kind": kind, "why": why, **({"run": run} if run else {})}][-ADAPTATIONS_KEPT:]


def _ensure_thread(p: dict[str, Any]) -> str:
    """The route's one thread: made once (a T code like any thread), made again only if it was removed. Under
    store.lock."""
    tid = p.get("thread") or ""
    if tid and tid in store.state["threads"]:
        return tid
    if tid:
        _adapt(p, "thread-recreated", f"{tid} was removed: the route gets a new thread")
    nums = [int(k[1:]) for k in store.allocated_codes() if k[:1] == "T" and k[1:].isdigit()]
    width = 1 if os.getenv("BOARD_THREAD_CODES") == "compact" else 2
    tid = f"T{max(nums or [0]) + 1:0{width}d}"
    where = str(config.DATA)
    store.state["threads"][tid] = {
        "id": tid, "displayId": tid, "uuid": str(uuid.uuid4()), "title": p["title"][:80],
        "goal": f"recurring process {p['id']} (route {p['routeId']}): {plain_schedule(p['schedule'])}", "where": where,
        "whereShort": "processes", "status": "need", "done": "", "left": "", "needs": "", "now": "", "options": [],
        "ccid": "", "cwd": where, "driver": "process", "driverNote": "", "run": "idle", "updated": store.now(),
        "mode": "default", "allowed": [], "engine": "", "model": "", "effort": "", "steering": False,
        "created": store.now(), "kind": "process", "processId": p["id"], "routeId": p["routeId"], "outcome": "open",
    }
    p["thread"] = tid
    return tid


ROUTES_LINK = "#app/stats/processes"


def _post_run(p: dict[str, Any], run: dict[str, Any], summary: str, detail: str) -> str:
    """The run lands on the route's thread: an answered message, needs you, the (deep-link) button. A failed run
    says where it stopped and links to the route's page instead. Under store.lock."""
    tid = _ensure_thread(p)
    t = store.state["threads"][tid]
    if run["status"] == "ok":
        label = "view report" if p.get("handler") == MORNING else "open"
        options = [{"label": label, "text": label, "rec": True, "process": p["id"]}]
        if p.get("deepLink"):
            options[0]["deep_link"] = p["deepLink"]
    else:
        options = [{"label": "open route", "text": "open route", "rec": True, "process": p["id"],
                    "deep_link": ROUTES_LINK}]
    t.update(status="need", title=p["title"][:80], needs=summary, done="", left="", now="", options=options,
             complete=False, updated=store.now(), processRun=run["n"], routeId=p["routeId"], outcome="open")
    t.pop("snoozeUntil", None)
    store.state["messages"].append({
        "id": uuid.uuid4().hex[:10], "thread": tid, "at": store.now(), "answeredAt": store.now(),
        "text": f"{p['title']} · run {run['n']} ({run['trigger']})", "answer": detail, "summary": summary,
        "state": "answered", "principal": "board", "answerPrincipal": "board:process", "processRun": run["n"],
        "process": p["id"], "routeId": p["routeId"], "lifecycleEpisode": tid})
    return tid


def _stations(p: dict[str, Any], now_s: float, trigger: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The handler's stations in order, outside every lock. A station that raises stops the run there: it is failed,
    the ones after it skipped. Returns the station records and the context they filled."""
    ctx: dict[str, Any] = {"now": now_s, "trigger": trigger, "adaptations": []}
    out: list[dict[str, Any]] = []
    failed = False
    for sid, label, fn in HANDLERS[p.get("handler") or MORNING]:
        if failed:
            out.append({"id": sid, "label": label, "status": "skipped"})
            continue
        t0 = time.monotonic()
        try:
            note = fn(ctx)
            out.append({"id": sid, "label": label, "status": "ok", "ms": int((time.monotonic() - t0) * 1000),
                        "note": str(note or "")[:200]})
        except Exception as e:
            failed = True
            ctx["error"] = {"station": sid, "why": f"{type(e).__name__}: {e}"[:240]}
            out.append({"id": sid, "label": label, "status": "failed", "ms": int((time.monotonic() - t0) * 1000),
                        "note": ctx["error"]["why"]})
    return out, ctx


def run(pid: str, trigger: str = "manual", *, now_s: float | None = None, slot: str = "") -> dict[str, Any]:
    """One run of a route now ("run now", its scheduled slot, or a retry). Returns the run record: its status, its
    stations in order with their timings, and its thread. The handler's stations run outside every lock (the morning
    report may ask GitHub and the peers); a slot already run, or running, is not run again. A failed scheduled run
    adapts: it is tried again after RETRY_S, doubling, at most MAX_RETRIES times."""
    now_s = time.time() if now_s is None else now_s
    with _lock:
        p = _read()["processes"].get(pid)
        if not p:
            raise KeyError(pid)
        if slot and (p.get("lastSlot") == slot or (pid, slot) in _running):
            return {"skipped": True, "slot": slot}
        _running.add((pid, slot))
    t0 = time.monotonic()
    try:
        stations, ctx = _stations(p, now_s, trigger)
        ok = "error" not in ctx
        if ok:
            summary, detail = ctx["summary"], ctx["detail"]
        else:
            err = ctx["error"]
            summary = f"run stopped at {err['station']}: {err['why']}"[:240]
            detail = f"{p['title']}: the run stopped at the {err['station']} station.\n- {err['why']}"
        with _lock:
            data = _read()
            p = data["processes"].get(pid)
            if not p:
                raise KeyError(pid)
            n = int(p.get("runCount") or 0) + 1
            record: dict[str, Any] = {"n": n, "at": _stamp(now_s), "trigger": trigger, "status": "ok" if ok else "failed",
                                      "summary": summary, "acked": False, "stations": stations}
            for a in ctx["adaptations"]:
                _adapt(p, a["kind"], a["why"], n)
            t1 = time.monotonic()
            with store.lock:
                tid = _post_run(p, record, summary, detail)
            stations.append({"id": "dispatch", "label": "post the run to the route's thread", "status": "ok",
                             "ms": int((time.monotonic() - t1) * 1000), "note": tid})
            stations.append({"id": "deliver", "label": "the owner opens it (deep link)", "status": "waiting"})
            record["thread"] = tid
            record["ms"] = int((time.monotonic() - t0) * 1000)
            if slot:
                record["slot"] = slot
                p["lastSlot"] = slot
            p["runCount"] = n
            p["runs"] = [*list(p.get("runs") or []), record][-RUNS_KEPT:]
            p["lastRunAt"] = record["at"]
            p["nextRunAt"] = _stamp(next_run(p["schedule"], max(now_s, store.ts(slot) if slot else now_s)))
            retries = int(p.get("retries") or 0)
            if ok:
                p["retries"] = 0
            elif trigger in ("schedule", "retry") and retries < MAX_RETRIES:
                wait = RETRY_S * (2 ** retries)
                p["retries"] = retries + 1
                p["nextRunAt"] = _stamp(now_s + wait)
                _adapt(p, "retry-scheduled", f"run {n} failed at {ctx['error']['station']}: "
                                             f"try {retries + 1} of {MAX_RETRIES} in {wait // 60} min", n)
            elif trigger in ("schedule", "retry"):
                p["retries"] = 0
                _adapt(p, "retries-exhausted", f"run {n} failed {MAX_RETRIES + 1} times: back to the schedule", n)
            if ok:
                data["snapshots"][pid] = {**ctx.get("snapshot", {}), "summary": summary, "run": n, "thread": tid,
                                          "process": pid, "routeId": p["routeId"]}
            _write(data)
    finally:
        with _lock:
            _running.discard((pid, slot))
    store.log_decision({"thread": tid, "decision": "process-run", "source": "board", "process": pid, "run": n,
                        "trigger": trigger, "status": record["status"], "route": p["routeId"]})
    store.save_and_push()
    return record


_running: set[tuple[str, str]] = set()


def ack(pid: str) -> dict[str, Any]:
    """The run was opened (the deep-link button): the deliver station is done, the latest run acked, and the thread
    settles into done until the next run."""
    with _lock:
        data = _read()
        p = data["processes"].get(pid)
        if not p:
            raise KeyError(pid)
        runs = p.get("runs") or []
        if not runs:
            raise ProcessError("this process has not run yet")
        last = runs[-1]
        last["acked"] = True
        last["ackedAt"] = store.now()
        for st in last.get("stations") or []:
            if st.get("id") == "deliver":
                st.update(status="ok", ms=max(0, store.ts(last["ackedAt"]) - store.ts(last.get("at"))) * 1000,
                          note="opened")
        tid = p.get("thread") or ""
        with store.lock:
            t = store.state["threads"].get(tid)
            if t is not None:
                t.update(status="done", needs="", options=[], updated=store.now(), outcome="done")
        _write(data)
    store.save_and_push()
    return {"ok": True, "process": pid, "thread": tid, "run": last["n"]}


def tick(now_s: float | None = None, *, background: bool = True) -> list[str]:
    """The watch (orch.WATCHES, every round of the events loop): every enabled route whose next slot (or retry) is
    due runs once for it, on its own thread so the events loop never waits on a report. Returns the routes started."""
    now_s = time.time() if now_s is None else now_s
    with _lock:
        due = [(pid, p["nextRunAt"], "retry" if p.get("retries") else "schedule")
               for pid, p in _read()["processes"].items()
               if p.get("enabled") and p.get("nextRunAt") and store.ts(p["nextRunAt"]) <= now_s
               and (pid, p["nextRunAt"]) not in _running and p.get("lastSlot") != p["nextRunAt"]]
    for pid, slot, trigger in due:
        if background:
            threading.Thread(target=_scheduled, args=(pid, slot, now_s, trigger), daemon=True,
                             name=f"process-{pid}").start()
        else:
            _scheduled(pid, slot, now_s, trigger)
    return [pid for pid, _, _ in due]


def _scheduled(pid: str, slot: str, now_s: float, trigger: str = "schedule") -> None:
    try:
        run(pid, trigger, now_s=now_s, slot=slot)
    except Exception as e:               # one broken route never stops the others (or the events loop)
        print(f"process {pid} failed: {type(e).__name__}: {e}", flush=True)


# ---- the morning report route: refresh -> summarize (-> dispatch -> deliver) -----------------------------------

REUSE_S = 600          # a report the morning report plugin made minutes ago is the scheduled run's, not made twice


def _morning_refresh(ctx: dict[str, Any]) -> str:
    """Station 1: make the multi-layer morning report (board/morning_report.py), or take the plugin's from minutes
    ago on a scheduled run (an adaptation, kept with the route)."""
    from . import morning_report as mr
    now_s, trigger = ctx["now"], ctx["trigger"]
    rep: dict[str, Any] | None = None
    if trigger == "schedule":
        with mr._lock:
            kept = mr.load_data().get("latest")
        age = abs(now_s - store.ts(str((kept or {}).get("generatedAt") or ""))) if isinstance(kept, dict) else None
        if age is not None and age < REUSE_S:
            rep = kept
            ctx["adaptations"].append({"kind": "reused-report",
                                       "why": f"the plugin made the report {int(age)} s before: not made twice"})
    note = "reused the plugin's report" if rep is not None else "made a fresh report"
    if rep is None:
        rep = mr.generate(now=now_s, scheduled=trigger == "schedule")
    if trigger == "schedule":            # the plugin's own daily report is this one: it is not made again today
        with mr._lock:
            data = mr.load_data()
            data["last_report_date"] = str(rep.get("date") or "")
            mr.save_data(data)
    ctx["report"] = rep
    return note


def _morning_summarize(ctx: dict[str, Any]) -> str:
    """Station 2: the run's crisp summary, its detail and the snapshot the route keeps."""
    rep, now_s = ctx["report"], ctx["now"]
    c = rep.get("counts") or {}
    ex = rep.get("executive") or {}
    incidents = [x for x in ex.get("incidents") or [] if isinstance(x, dict)]
    decisions = int(c.get("decision_points") or 0)
    summary = (f"{decisions} decision point{'' if decisions == 1 else 's'} · {c.get('merged', 0)} merged · "
               f"{c.get('retried_merged', 0)} merged after retries · {c.get('not_merged', 0)} open · "
               f"{c.get('stale', 0)} stale · {len(incidents)} incident{'' if len(incidents) == 1 else 's'}")
    highlights = [str(h.get("text") or "") for h in ex.get("highlights") or [] if isinstance(h, dict)][:7]
    ctx["summary"] = summary
    ctx["detail"] = "\n".join([f"Morning report for {rep.get('date') or ''}: {summary}.",
                               *(f"- {h}" for h in highlights if h),
                               *(f"- incident: {x.get('text') or x.get('kind')}" for x in incidents[:5])])
    ctx["snapshot"] = {"at": _stamp(now_s), "date": rep.get("date") or "", "generatedAt": rep.get("generatedAt") or "",
                       "counts": dict(c), "highlights": highlights, "incidents": len(incidents),
                       "kpis": [{"key": k.get("key"), "label": k.get("label"), "display": k.get("display")}
                                for k in ex.get("kpis") or [] if isinstance(k, dict)]}
    return summary


Station = tuple[str, str, Callable[[dict[str, Any]], str]]
# handler -> its own ordered stations (dispatch and deliver follow every route)
HANDLERS: dict[str, list[Station]] = {MORNING: [
    ("refresh", "make the multi-layer morning report", _morning_refresh),
    ("summarize", "summarize it for the route's thread", _morning_summarize),
]}
HANDLER_LINKS: dict[str, str] = {MORNING: MORNING_LINK}                  # handler -> its default deep link
