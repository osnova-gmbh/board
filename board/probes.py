"""Probe threads (the engine's "spawn" decision): their limits, creating them, and the result going back to the parent."""
import pathlib
import re
import time
from collections.abc import Callable
from typing import Any
from . import agents, config, engines, events, status, store, textrules, threads, useronly
from .shapes import Thread, Message, Summary, Option, Spawn

CHANGE_REQUEST = re.compile(r"(?i)^\W*(?:(?:please|now|then|ok(?:ay)?|yes|go ahead(?: and)?|so)[,:]?\s+)*"
                            r"(edit|change|modify|fix|implement|write|create|add|commit|push|delete|remove|rename|refactor|"
                            r"install|apply|patch|git init|initiali[sz]e|update|set up|move|merge|deploy|make the change)\b")
PERMISSION_WALL = re.compile(r"(?i)(plan mode|file editing|edit(?:s|ing)? (?:is |are )?(?:enabled|disabled|blocked|not allowed)|"
                             r"with edit enabled|allow (?:the )?writes?\b|permission|not permitted|can'?t (?:edit|write|change))")


def work_thread_option(text: str) -> Option:
    return {"label": "make a work thread for this", "text": "Make a work thread for this: " + text, "rec": True}


def work_thread_from_probe(ptid: str, request: str) -> str:
    """A read-only probe asked to change files: the change runs in a new work thread in the same folder, with what the
    probe found; the probe itself stays read-only."""
    with store.lock:
        p = store.state["threads"][ptid]
        last = next((m for m in reversed(store.state["messages"]) if m["thread"] == ptid and m.get("answer")
                     and m.get("state") == "answered"), None)
        found = textrules.short((last or {}).get("summary") or (last or {}).get("answer") or "", 1500)
        cwd, ptitle = p["cwd"], p.get("title", "")
    words = " ".join(request.split())
    title = (words[:60].rsplit(" ", 1)[0] + "…") if len(words) > 60 else words
    first = (f"{request}\n\n(This continues a read-only check on the board, thread {ptid}: {ptitle}. "
             f"What it found:\n{found or '-'})")
    ntid = threads.new_thread(title.lower(), words[:140], cwd, first, f"from {ptid} · {pathlib.Path(cwd).name}")
    with store.lock:
        p["movedTo"], p["options"] = ntid, []
        p["needs"] = f"the change runs in work thread {ntid}"
        if p.get("probeDone") and p.get("run") != "running" and ptid not in store.procs:
            p["status"], p["complete"] = "done", False
    store.log_decision({"thread": ptid, "decision": "work-thread", "child": ntid, "source": "user"})
    store.save_and_push()
    return ntid
PROBES_DIR = config.DATA / "probes"


def open_probes(parent: str | None = None) -> list[str]:
    """Probe threads that haven't handed their result back yet (for one parent, or all)."""
    # A copy of the items: callers such as the decision prompt run without store.lock while threads come and go.
    return [k for k, v in list(store.state["threads"].items()) if v.get("kind") == "probe" and not v.get("probeDone")
            and (parent is None or v.get("spawned_by") == parent)]


def probe_folder(parent_tid: str, parent_t: Thread, raw: str | None) -> tuple[pathlib.Path | None, str]:
    """The parent's own folder, or a scratch folder under data\\probes. Returns (path, error)."""
    raw = (raw or "").strip().strip('"\'')
    root = PROBES_DIR.resolve()
    if not raw or raw.lower() in ("scratch", "sandbox", "-", "none", "new"):
        return root / f"{parent_tid}-{time.strftime('%Y%m%d-%H%M%S')}", ""
    p = pathlib.Path(raw)
    if not p.is_absolute():
        return None, "the folder must be the parent's folder or 'scratch'"
    p = p.resolve()
    if parent_t.get("cwd") and p == pathlib.Path(parent_t["cwd"]).resolve():
        return p, ""
    if p == root or root in p.parents:
        return p, ""
    return None, f"{p} is neither the parent's folder nor under the board's\\data\\probes"


def probe_first_message(probe_tid: str, parent_tid: str, question: str, evidence: str) -> str:
    q, e = question.strip().rstrip("."), (evidence or "what you checked and its output").strip().rstrip(".")
    return (f"Find out {q}. Collect evidence: {e}. Experiment only in your own sandbox; change nothing outside it. "
            "End with RESULT / EVIDENCE / CONFIDENCE lines\n"
            f"(You are probe {probe_tid} for thread {parent_tid}. Read-only by default; experiments only in your own Docker sandbox "
            f"labelled board.thread={probe_tid}, removed afterwards. Stop after this one answer.)\n"
            "RESULT: <the answer in one line>\nEVIDENCE: <the commands, files or outputs that show it, one line>\n"
            "CONFIDENCE: <high | medium | low>\nthen the usual DONE / LEFT / NEEDS YOU / GOAL REACHED / CHECKPOINT lines.")


def spawn_check(tid: str, t: Thread, spec: Spawn | None, now_s: float | None = None) -> tuple[pathlib.Path | None, str]:
    """Every probe limit, in the server. Returns (folder, '') when allowed, else (None, reason)."""
    now_s = now_s or time.time()
    if tid == "ORCH":
        return None, "never from ORCH"
    if t.get("kind") == "probe":
        return None, "a probe can't spawn probes"
    if not spec or not spec.get("question"):
        return None, "no SPAWN line with a question"
    if len(open_probes(tid)) >= config.PROBES_PER_PARENT:
        return None, f"{tid} already has an open probe ({', '.join(open_probes(tid))})"
    if len(open_probes()) >= config.PROBES_AT_ONCE:
        return None, f"{config.PROBES_AT_ONCE} probes are already open on the board"
    day = [k for k, v in store.state["threads"].items() if v.get("kind") == "probe" and store.ts(v.get("created")) >= now_s - 86400]
    if len(day) >= config.PROBES_PER_DAY:
        return None, f"{len(day)} probes in the last 24 hours (limit {config.PROBES_PER_DAY})"
    folder, err = probe_folder(tid, t, spec.get("folder"))
    if err:
        return None, err
    if useronly.affirms_user_only(probe_first_message("T?", tid, spec["question"], spec.get("evidence", ""))):
        return None, "the probe's task touches something only you may approve"
    return folder, ""


def probe_engine() -> str:
    """Engine for a new probe thread: active continuity.order.probe, Antigravity when board own runs use
    Antigravity, else config.PROBE_ENGINE (Claude by default so --max-budget-usd enforces the cap)."""
    cont = agents._continuity_own_order("probe")
    if cont:
        return cont[0]
    if agents.own_engine("probe") == engines.ANTIGRAVITY:
        return engines.ANTIGRAVITY
    return str(config.PROBE_ENGINE.get("engine") or engines.CLAUDE)


def start_probe(tid: str, t: Thread, spec: Spawn, folder: pathlib.Path, reason: str,
                eligible: Callable[[], bool] | None = None) -> str:
    """Create the probe thread (kind probe, spawned_by the parent); its first run starts at once.
    The parent is marked waiting BEFORE the probe's run starts: a probe that finishes at once still finds it waiting."""
    folder.mkdir(parents=True, exist_ok=True)
    scratch = PROBES_DIR.resolve() in folder.resolve().parents
    # isolation enforced by the CLI, never only by the prompt:
    # - in the parent's own folder: plan mode (read-only)
    # - in its scratch folder: acceptEdits, so file edits are accepted only inside that folder, and every shell command
    #   goes through the board's permission path (read-only ones are allowed at once, anything else is a card for the user)
    read_only: dict[str, Any] = {"mode": "acceptEdits"} if scratch else {"mode": "plan"}
    first = lambda ptid: probe_first_message(ptid, tid, spec["question"], spec.get("evidence", ""))

    created: list[str] = []

    def parent_waits(ptid: str) -> None:            # called under the lock, before the probe's first run
        created.append(ptid)
        t["waitingProbe"] = ptid
        t["needs"] = f"waiting for probe {ptid}"
        t["status"] = "working"

    probe_opts = {**config.PROBE_ENGINE, "engine": probe_engine()}
    try:
        return threads.new_thread("probe: " + spec["title"], spec["question"], str(folder), first, f"probe for {tid} · {folder.name}",
                          on_created=parent_waits, eligible=eligible,
                          kind="probe", spawned_by=tid, probeQuestion=spec["question"], **probe_opts,
                          probeScratch=scratch, **read_only)
    except Exception:
        with store.lock:                                   # the probe never started: its parent doesn't wait for it
            if created and t.get("waitingProbe") == created[0]:
                t.pop("waitingProbe", None)
                t["status"] = "need"
            for ptid in created:
                store.state["threads"].get(ptid, {})["probeDone"] = True
        raise


def probe_handback(tid: str, t: Thread, msg: Message, live: list[str]) -> tuple[str | None, str, Summary]:
    """A probe's run ended: build the report for its parent and close the probe. Called under the lock."""
    s = textrules.parse_summary(msg.get("answer") or "")
    cost = msg.get("cost")
    over = cost is not None and cost >= config.PROBE_COST_CAP * 0.98
    head = f"probe result for: {textrules.short(t.get('probeQuestion') or t.get('goal'), 200)}."
    if s.get("result"):
        body = f"RESULT: {s['result']} EVIDENCE: {s.get('evidence') or '-'} CONFIDENCE: {s.get('confidence') or '-'}"
    else:
        partial = next((x for x in reversed(live or []) if x and not x.startswith("·")), "") or msg.get("answer") or ""
        why = (f"it reached its ${config.PROBE_COST_CAP:.2f} cost cap" if over or "budget" in (msg.get("answer") or "").lower()
               else "it was stopped" if msg.get("state") == "stopped" else "it ended without RESULT lines")
        body = f"No RESULT: {why}. What it had: {textrules.short(partial, 600)} CONFIDENCE: low"
    t["probeDone"] = True
    t["complete"] = True
    t["needs"] = "probe finished and reported to " + (t.get("spawned_by") or "?") + ": confirm with move to done"
    t["options"] = []
    return t.get("spawned_by"), f"{head} {body}", s


def deliver_probe_result(parent: str, ptid: str, text: str) -> str | None:
    """The probe's report goes to its parent through enqueue(); the parent then goes on through the engine as usual."""
    from .plugins.core.orchestration import reviews
    pt = store.state["threads"].get(parent)
    if not pt:
        return None
    if pt.get("kind") == "review" and pt.get("reviewOf"):
        # a probe of a review thread: its result is a review finding for the reviewed thread to fix, not a question
        # for the review thread (11 Dec: T133's six findings reached T126 only, and T123 never heard of them)
        reviews.forward_findings(parent, f"probe {ptid} reported:\n{text}", ptid)
        return "review"
    with store.lock:
        if pt.get("waitingProbe") == ptid:
            pt.pop("waitingProbe", None)
        if (pt.get("needs") or "").startswith(f"waiting for probe {ptid}"):
            pt["needs"] = ""                         # no stale "waiting" line: the result is here
    if useronly.affirms_user_only(text):
        reason = f"probe {ptid} reported something only you may approve"
        store.log_decision({"thread": parent, "decision": "ask-user", "reason": reason, "ask_user": textrules.short(text, 300), "source": "probe",
                      "from": ptid})
        with store.lock:
            pt["needs"] = f"{reason}: {textrules.short(text, 160)}"
            pt["status"] = "need"
            pt["options"] = status.fallback_options(pt)
            pt["lastDecision"] = {"kind": "ask-user", "words": "asks you", "short": textrules.short(text, 70), "reason": reason,
                                  "at": store.now(), "source": "probe"}
        store.save_and_push()
        events.record_event(parent, "ask-user", f"{reason}: {textrules.short(text, 120)}", events.event_level("ask-user", ""))
        return "ask-user"
    store.log_decision({"thread": parent, "decision": "probe-result", "from": ptid, "message": textrules.short(text, 600), "source": "probe"})
    threads.enqueue(parent, f"Orchestrator (from {ptid}): {text}", by_orch=True, orch_kind="probe",
            orch_reason=f"the result of probe {ptid}")
    return "sent"
