"""What the page receives: GET /api/state, and the live updates of GET /api/events. Not the whole state.

state.json keeps every message of every thread (9.7 MB, 1636 messages on 11 Dec), and every change sent all of it to
every open page. The page shows per thread what its view shows without asking for more (the user, 11 Dec: "only the
last message with the state ... the rest only if I click on it, which I almost never do"):
  - the thread's latest answer and every message after it (the answer's buttons, "sent ✓", what waits)
  - every message still waiting or running (queued, running, steering, pending, held)
  - the orchestrator's chat: its last ORCH_KEEP messages as well (its panel is a conversation)
threads[id].olderCount says how many of a thread's messages are left out; GET /api/messages?thread=<id> (thread_view)
gives all of them, with the thread's permissions, when the user asks for earlier messages.
Permissions: the waiting and deciding ones, and the "no answer" ones of the messages that are sent (each is said
under the message it was tried in); threads[id].autoAllowed counts the steps "always allow" let through.
A finished run's live text is left out (the page shows it only while the run goes and its summary is written).

Live updates send only what changed (Feed): the page gets the whole page state once when it connects
({"full": true, ...}), then per change {"threads": {"set": {id: thread}, "del": [ids]}, "messages": {"set": [...],
"order": [ids]}, "permissions": {...}, "alwaysAllowed": {...}, "batches": {...}}, each part only when something in it changed; "order"
comes when entries came, went or moved. The page applies every update in order (applyPush in static/board.js).
"""
from __future__ import annotations

import json
import queue
import threading
import time
from dataclasses import fields
from typing import Any

from . import config, stops

ORCH_KEEP = 20
CHAT_ROWS = config.ORCH_LIKE    # ORCH and Super: never counted in a tab, their chats kept longer
ACTIVE = ("queued", "running", "steering", "pending", "held", "intake")
_ACTIVE_SET = frozenset(ACTIVE)
KEYS = ("threads", "messages", "permissions", "alwaysAllowed", "batches")    # the parts of the state the page reads
# Internal backend bookkeeping on threads that the browser never reads (saves ~280 KB on large boards).
THREAD_INTERNAL = frozenset({"reviewSeen", "reviewFix", "reviewRecheck", "reviewOk"})
# A waiting row on the lazy page: what its row and card draw, without its goal or history. Its question (needs), its
# buttons (options), "goal reached" (complete) and a message from another board waiting for its click (federationHeld)
# stay: a snoozed question keeps its buttons on the Waiting tab, and "decide again" its mark (redecidable).
_WAITING_STUB_KEYS = frozenset({
    "id", "uuid", "displayId", "title", "status", "tab", "updated", "effective", "pinned", "snoozeUntil",
    "needs", "options", "complete", "federationHeld",
    "hold", "waitFor", "startWhen", "slotWait", "waitingReview", "waitingProbe",
    "waitingWinVerify", "trunkQueue", "pr", "limit", "handoff", "parked", "batch", "whereShort",
    "where", "cwd", "engine", "model", "cloud", "cloudUrl", "cloudProvider", "localWhy",
    "runModel", "runEffort", "cloudModel", "cloudEffort", "effort", "ultracode", "size",
    "tags", "driver", "olderCount", "autoAllowed", "localWorktreePending", "cloudPaused", "redecidable",
    "capability_profile",
    "parent_orch_conversation_id", "parent_orch_turn_id",
})
BACKLOG = 200            # a stalled page reconnects for a fresh snapshot after this many updates


def needs_live(m: dict[str, Any]) -> bool:
    """The page shows a message's live text while its run goes and while its answer waits for a summary."""
    return m.get("state") in ("running", "steering", "intake") or (
        m.get("state") == "answered" and m.get("summary") is None and not m.get("summaryError"))


def _msg(m: dict[str, Any]) -> dict[str, Any]:
    return m if "live" not in m or needs_live(m) else {k: v for k, v in m.items() if k != "live"}


def kept(msgs: list[dict[str, Any]], tid: str, *, limit: int | None = None) -> list[int]:
    """Indexes (into msgs, one thread's messages in order, deleted ones left out) of those the page gets."""
    if limit is not None and tid not in CHAT_ROWS:
        start = max(0, len(msgs) - max(1, limit))
        keep = {i for i, m in enumerate(msgs) if i >= start or m.get("state") in ACTIVE}
        return sorted(keep)
    last = max((i for i, m in enumerate(msgs) if m.get("answer")), default=len(msgs) - 1)
    keep = {i for i, m in enumerate(msgs) if i >= last or m.get("state") in ACTIVE}
    if tid in CHAT_ROWS:
        keep |= set(range(max(0, len(msgs) - ORCH_KEEP), len(msgs)))
    return sorted(keep)


def repeat(messages: list[dict[str, Any]], tid: str, text: str) -> bool:
    """The same text was sent to the thread and not answered yet: it waits or runs, or it came after the thread's
    latest answer. POST /api/send refuses such a repeat (a double click), and the page marks the button "sent ✓" by
    the same rule (optSent in static/board.js). A button an answer offers again after that is a new request (11 Dec:
    "start t4 when bootstrap passes" stayed grey in the orchestrator's chat for good because it was sent once before,
    and its row button was refused with only a small line)."""
    ms = [m for m in messages if isinstance(m, dict) and m.get("thread") == tid and m.get("state") != "deleted"]
    last = max((i for i, m in enumerate(ms) if m.get("answer")), default=-1)
    return any(str(m.get("text") or "").strip() == text.strip() and (i > last or m.get("state") in ACTIVE)
               for i, m in enumerate(ms))


def _waiting_stub(nt: dict[str, Any]) -> dict[str, Any]:
    stub = {k: v for k, v in nt.items() if k in _WAITING_STUB_KEYS}
    stub["lazyStub"] = True
    return stub


def _recent_from_db(state: dict[str, Any], raw_threads: dict[str, dict[str, Any]],
                    only_tid: str | None) -> tuple[dict[str, list[dict[str, Any]]], dict[str, int]] | None:
    from . import store
    from .db import SqliteBoardStore
    if state is not store.state:
        return None
    repo = store.board_store()
    if not isinstance(repo, SqliteBoardStore) or not store.db_synced(repo):
        return None
    if only_tid is not None:
        limits = {only_tid: ORCH_KEEP if only_tid in CHAT_ROWS else 2}
    else:
        limits = {
            tid: (ORCH_KEEP if tid in CHAT_ROWS else 2)
            for tid, t in raw_threads.items()
            if tid in CHAT_ROWS or t.get("status") != "done" or t.get("run") == "running"
        }
    return repo.read_recent_messages(limits, active_states=ACTIVE)


def _tails(messages: list[Any]) -> dict[str, list[dict[str, Any]]]:
    """Each thread's latest message that is not a review's, then its latest message (once when they are the same), from
    the whole history: all that decisions.offers_again reads of a thread's messages. For a page that read only each
    thread's latest messages. Only messages filed under a thread's id as such count (not a number for its name), as
    in decisions.waiting_threads."""
    last: dict[str, dict[str, Any]] = {}
    last_own: dict[str, dict[str, Any]] = {}
    for m in messages:
        tid = m.get("thread") if isinstance(m, dict) else None
        if isinstance(tid, str) and m.get("state") != "deleted":
            last[tid] = m
            if not m.get("review") and not m.get("reviewThread"):
                last_own[tid] = m
    tails: dict[str, list[dict[str, Any]]] = {}
    for tid, m in last.items():
        own = last_own.get(tid)
        tails[tid] = [m] if own is None or own is m else [own, m]
    return tails


def _last_stamp(ms: Any) -> str:
    """The latest of the messages' at / startedAt / answeredAt stamps ("" for none). A plain loop: page_state calls it
    for every done thread over all of its messages (50k on a big board), where the nested generator cost ~50 ms."""
    best = ""
    for m in ms:
        for k in ("at", "startedAt", "answeredAt"):
            v = m.get(k)
            if v:
                v = v if isinstance(v, str) else str(v)
                if v > best:
                    best = v
    return best


def _done_scan(ms: list[dict[str, Any]]) -> tuple[list[int], str]:
    """(indexes of the active messages, latest stamp when none is active) of a done thread's messages."""
    idx: list[int] = []
    best = ""
    for i, m in enumerate(ms):
        if m.get("state") in _ACTIVE_SET:
            idx.append(i)
        elif not idx:
            for k in ("at", "startedAt", "answeredAt"):
                v = m.get(k)
                if v:
                    v = v if isinstance(v, str) else str(v)
                    if v > best:
                        best = v
    return idx, ("" if idx else best)


_EFFECTIVE_FIELDS = tuple(f.name for f in fields(stops.Effective))


def _effective_dict(e: stops.Effective) -> dict[str, Any]:
    """asdict() of the flat Effective without its recursive deep copy (all fields are str)."""
    return {name: getattr(e, name) for name in _EFFECTIVE_FIELDS}


def page_state(state: dict[str, Any], *, lazy: bool = False, tabs: set[str] | None = None,
               only_tid: str | None = None, use_db: bool = False) -> dict[str, Any]:
    """The page's state (see the module's note). Call with store.lock held."""
    from . import decisions, status
    raw = state.get("threads")
    raw_threads = {k: t for k, t in raw.items() if isinstance(t, dict)} if isinstance(raw, dict) else {}
    messages = state.get("messages")
    messages = messages if isinstance(messages, list) else []
    single_target = only_tid if (only_tid is not None and only_tid in raw_threads) else None
    db_loaded = _recent_from_db(state, raw_threads, only_tid) if use_db and (lazy or only_tid is not None or tabs is not None) else None
    # the database gives each thread's latest messages only: "decide again" reads the whole history, as the server does
    tails = _tails(messages) if db_loaded is not None else None
    by: dict[str, list[dict[str, Any]]] = {}
    counts: dict[str, int] = {}
    if db_loaded is not None:
        by, counts = db_loaded
    elif single_target is not None:
        ms_only = [m for m in messages if isinstance(m, dict) and m.get("thread") == single_target and m.get("state") != "deleted"]
        if ms_only:
            by[single_target] = ms_only
            counts[single_target] = len(ms_only)
    elif lazy and tabs is None:
        # Done threads are omitted in lazy mode unless they have an active message/run/card;
        # avoid collecting their thousands of historical answered messages into `by`.
        done_tids = {tid for tid, t in raw_threads.items() if tid not in CHAT_ROWS and t.get("status") == "done"}
        for m in messages:
            if isinstance(m, dict):
                mst = m.get("state")
                if mst != "deleted":
                    tid_m = str(m.get("thread"))
                    counts[tid_m] = counts.get(tid_m, 0) + 1
                    if tid_m not in done_tids or mst in _ACTIVE_SET:
                        by.setdefault(tid_m, []).append(m)
    else:
        for m in messages:
            if isinstance(m, dict) and m.get("state") != "deleted":
                tid_m = str(m.get("thread"))
                by.setdefault(tid_m, []).append(m)
                counts[tid_m] = counts.get(tid_m, 0) + 1
    auto: dict[str, int] = {}
    relevant_perms: list[dict[str, Any]] = []
    cards: set[str] = set()
    open_cards: set[str] = set()         # a card waiting or being decided: "decide again" waits for it
    permissions = state.get("permissions")
    for p in permissions if isinstance(permissions, list) else ():
        if not isinstance(p, dict):
            continue
        tid = str(p.get("thread"))
        if single_target is not None and tid != single_target:
            continue
        if p.get("auto") and p.get("by") not in ("your no", "no answer"):
            auto[tid] = auto.get(tid, 0) + 1
        pstate = p.get("state")
        if pstate in ("waiting", "deciding"):
            open_cards.add(tid)
        if pstate == "waiting":
            cards.add(tid)
            relevant_perms.append(p)
        elif pstate == "deciding" or p.get("by") == "no answer":
            relevant_perms.append(p)
    now = time.time()
    threads: dict[str, dict[str, Any]] = {}
    kept_msgs_by_tid: dict[str, list[dict[str, Any]]] = {}
    first: dict[str, str] = {}
    tab_counts: dict[str, int] = {"need": 0, "working": 0, "paused": 0, "waiting": 0, "done": 0, "all": 0}
    target_tids = [single_target] if single_target is not None else list(raw_threads)
    for tid in target_tids:
        t = raw_threads[tid]
        ms = by.get(tid, [])
        total_ms = counts.get(tid, len(ms))
        is_done = t.get("status") == "done" and tid not in CHAT_ROWS
        if is_done:
            # one pass over a done thread's messages: the active ones it still shows, and its latest stamp
            idx, done_last = _done_scan(ms)
            visible = [ms[i] for i in idx] if idx else []
        else:
            idx = kept(ms, tid, limit=2 if (lazy or only_tid is not None) else None)
            visible = [ms[i] for i in idx]
            done_last = ""
        tab = status.board_tab(t, visible, [], now, waiting_cards=cards)
        if tid not in CHAT_ROWS:
            tab_counts[tab] = tab_counts.get(tab, 0) + 1
            tab_counts["all"] += 1
        if tabs is not None:
            if tid in CHAT_ROWS or (tab not in tabs and "all" not in tabs):
                continue
            if tab == "done":
                visible = []
        elif lazy and tid not in CHAT_ROWS:
            if tab == "done":
                continue
            if tab == "waiting":
                visible = []
        if is_done and not idx and not ms:
            src_ms = (
                [m for m in messages if isinstance(m, dict) and m.get("thread") == tid and m.get("state") != "deleted"]
                if total_ms > 0 else ()
            )
            if src_ms:
                done_last = _last_stamp(src_ms)
        older_count = max(0, total_ms - len(visible))
        if visible:
            m0 = visible[0]
            first[tid] = str(m0.get("startedAt") or m0.get("at") or "")
            kept_msgs_by_tid[tid] = visible
        nt = {k: v for k, v in t.items() if k not in THREAD_INTERNAL}
        nt["tab"] = tab
        # the page offers "decide again" exactly where the server would take the thread now (decisions.offers_again)
        if decisions.offers_again(tid, t, ms if tails is None else tails.get(tid, []), open_cards):
            nt["redecidable"] = True
        # the Needs-you "accept (N)" counts exactly the threads the bulk accept closes now (status.bulk_acceptable);
        # the database gives only each thread's latest messages, the rule reads them all
        if t.get("complete") and tab == "need" and status.bulk_acceptable(
                tid, t, ms if db_loaded is None else [m for m in messages if isinstance(m, dict) and m.get("thread") == tid],
                open_cards, tab):
            nt["acceptable"] = True
        t_runnable = status.runnable_states(t)
        facts = stops.Facts(running=t.get("run") == "running", deciding=status.deciding(t),
                            summarizing=bool(t.get("needAfterSummary")),
                            queued=any(m.get("state") in t_runnable and not (m.get("federationHeld") and not m.get("federationReleasedBy")) for m in ms), permission=tid in cards)
        nt["effective"] = _effective_dict(stops.effective_state(t, now, facts))
        nt["olderCount"] = older_count
        if t.get("hold"):
            from . import holds       # late: holds imports store, which imports this module
            hard = holds.hard_reason(t)       # a hold a bulk "resume" never lifts (owner, stop order, customer, production)
            if hard:
                nt["holdHard"] = hard
        nt["autoAllowed"] = auto.get(tid, 0)
        parent_tid = str(t.get("reviewOf") or t.get("parent") or "")
        if parent_tid and parent_tid in raw_threads and not nt.get("parentTitle"):
            nt["parentTitle"] = str(raw_threads[parent_tid].get("title") or "")
        if done_last and done_last > str(nt.get("updated") or ""):
            nt["updated"] = done_last
        if lazy and tabs is None and only_tid is None and tid not in CHAT_ROWS and tab == "waiting":
            nt = _waiting_stub(nt)
        threads[tid] = nt
    if "ORCH" in threads:                   # the review round's setting and last result: ORCH's panel and the menu
        r: dict[str, Any] = state.get("orchRounds") or {}
        r = r if isinstance(r, dict) else {}
        threads["ORCH"]["rounds"] = {"on": r.get("on") is not False, "every_min": r.get("every_min") or 15,
                                     "last": r.get("last") if isinstance(r.get("last"), dict) else None}
    emitted_messages: list[dict[str, Any]] = []
    if db_loaded is None and only_tid is None and tabs is None:
        for tid_o, ms_o in by.items():
            if tid_o not in raw_threads:
                idx_o = kept(ms_o, tid_o, limit=2 if lazy else None)
                kept_msgs_by_tid[tid_o] = [ms_o[i] for i in idx_o]
        kept_ids = {id(m) for ms_list in kept_msgs_by_tid.values() for m in ms_list}
        emitted_messages = [_msg(m) for m in messages if isinstance(m, dict) and id(m) in kept_ids]
    else:
        for tid in target_tids:
            for m in kept_msgs_by_tid.get(tid, []):
                emitted_messages.append(_msg(m))
    filter_threads = lazy or tabs is not None or only_tid is not None
    perms = [
        p for p in relevant_perms
        if (str(p.get("thread")) in threads if filter_threads else True)
        and (p.get("state") in ("waiting", "deciding") or (
            p.get("by") == "no answer" and str(p.get("at") or "") >= first.get(str(p.get("thread")), "~")))
    ]
    raw_b = state.get("batches")
    raw_batches: dict[str, Any] = raw_b if isinstance(raw_b, dict) else {}
    if lazy or tabs is not None or only_tid is not None:
        used_batches = {t.get("batch") for t in threads.values() if t.get("batch")}
        batches: dict[str, Any] = {bid: b for bid, b in raw_batches.items() if bid in used_batches}
    else:
        batches = raw_batches
    out: dict[str, Any] = {
        "threads": threads,
        "messages": emitted_messages,
        "permissions": perms,
        "batches": batches,
        "alwaysAllowed": state.get("alwaysAllowed") or {},
    }
    # A single thread cannot provide totals for the whole board.
    if only_tid is None and (lazy or tabs is not None):
        out["tabCounts"] = tab_counts
    return out


def thread_view(state: dict[str, Any], tid: str) -> dict[str, Any]:
    """GET /api/messages?thread=<id>: all of a thread's messages (deleted ones left out) and its permissions."""
    return {"thread": tid,
            "messages": [_msg(m) for m in state.get("messages") or []
                         if isinstance(m, dict) and m.get("thread") == tid and m.get("state") != "deleted"],
            "permissions": [p for p in state.get("permissions") or [] if isinstance(p, dict) and p.get("thread") == tid]}


def _rows_of(rows: Any, tids: set[str]) -> list[dict[str, Any]]:
    """The rows (messages or permissions) filed under one of the threads, in order: one pass, no per-row isinstance."""
    if not isinstance(rows, list):
        return []
    try:
        return [r for r in rows if r.get("thread") in tids]
    except (AttributeError, TypeError):           # a row that is not a dict, or an unhashable thread: the careful way
        return [r for r in rows if isinstance(r, dict) and isinstance(r.get("thread"), str) and r.get("thread") in tids]


def _dumps(x: Any) -> str:
    return json.dumps(x, separators=(",", ":"))


class Feed:
    """The live updates: what the pages last got (each entry's JSON), and the open pages' queues. Used under store.lock."""

    def __init__(self, *, lazy: bool = False) -> None:
        self.lazy = lazy
        self.threads: dict[str, str] = {}
        self.messages: dict[str, str] = {}
        self.mthread: dict[str, str] = {}
        self.morder: list[str] = []
        self.perms: dict[str, str] = {}
        self.pthread: dict[str, str] = {}
        self.porder: list[str] = []
        self.allowed = "{}"
        self.batches = "{}"
        self.tab_counts = '{"need":0,"working":0,"paused":0,"waiting":0,"done":0,"all":0}'
        # Lazy pages leave Done rows out: the ids counted under "done" that the pages don't hold. A change to one of
        # them that keeps it done shows nowhere, so it needs no rebuild of the whole page.
        self.done_ids: set[str] = set()
        # each mirrored thread's tab, so a one-thread push adjusts tabCounts without parsing the row's JSON back
        self.thread_tabs: dict[str, str] = {}
        self.batch_tids: set[str] = set()
        self.stats_version = 0
        self.seq = 0
        self.ready = False
        self._listeners_lock = threading.Lock()
        self.listeners: list[queue.Queue[str]] = []

    @staticmethod
    def _list(items: list[dict[str, Any]], seen: dict[str, str]) -> tuple[dict[str, str], list[str], list[str]]:
        now: dict[str, str] = {}
        ids: list[str] = []
        changed: list[str] = []
        for x in items:
            i = str(x.get("id"))
            if i in now:                         # an id twice: the second one gets its own key, so nothing is lost
                i = f"{i}#{len(ids)}"
            txt = _dumps(x)
            now[i] = txt
            ids.append(i)
            if seen.get(i) != txt:
                changed.append(i)
        return now, ids, changed

    def update(self, state: dict[str, Any], *, use_db: bool = False) -> str:
        """Bring the mirror up to date; the update for the pages ("" when nothing they get changed)."""
        page = page_state(state, lazy=self.lazy, use_db=use_db)
        out: list[str] = []
        th = {tid: _dumps(t) for tid, t in page["threads"].items()}
        tset = [i for i, txt in th.items() if self.threads.get(i) != txt]
        tdel = [i for i in self.threads if i not in th]
        if tset or tdel:
            out.append('"threads":{"set":{' + ",".join(f"{json.dumps(i)}:{th[i]}" for i in tset) + '},"del":' + _dumps(tdel) + "}")
        self.threads = th
        self.thread_tabs = {tid: str(t.get("tab") or "") for tid, t in page["threads"].items()}
        self.batch_tids = {tid for tid, t in page["threads"].items() if t.get("batch")}
        if self.lazy:
            raw = state.get("threads")
            self.done_ids = ({tid for tid, t in raw.items() if tid != "ORCH" and isinstance(t, dict) and tid not in th}
                             if isinstance(raw, dict) else set())
        for key, items in (("messages", page["messages"]), ("permissions", page["permissions"])):
            seen, order = (self.messages, self.morder) if key == "messages" else (self.perms, self.porder)
            now, ids, changed = self._list(items, seen)
            if changed or ids != order:
                part = f'"{key}":{{"set":[' + ",".join(now[i] for i in changed) + "]"
                if ids[:len(order)] != order:     # not only added at the end: entries went or moved
                    part += ',"order":' + _dumps(ids)
                out.append(part + "}")
            if key == "messages":
                self.messages, self.morder = now, ids
                self.mthread = {i: x.get("thread", "") for i, x in zip(ids, items, strict=True)}
            else:
                self.perms, self.porder = now, ids
                self.pthread = {i: str(x.get("thread")) for i, x in zip(ids, items, strict=True)}
        al = _dumps(page["alwaysAllowed"])
        if al != self.allowed:
            out.append(f'"alwaysAllowed":{al}')
            self.allowed = al
        batches = _dumps(page["batches"])
        if batches != self.batches:
            out.append(f'"batches":{batches}')
            self.batches = batches
        if self.lazy and "tabCounts" in page:
            tc = _dumps(page["tabCounts"])
            if tc != self.tab_counts:
                out.append(f'"tabCounts":{tc}')
                self.tab_counts = tc
        self.ready = True
        if not out:
            return ""
        self.seq += 1
        return "{" + f'"seq":{self.seq},' + ",".join(out) + "}"

    def full(self) -> str:
        """The whole page state as the mirror holds it."""
        extra = f',"tabCounts":{self.tab_counts}' if self.lazy else ""
        return ("{" + f'"full":true,"seq":{self.seq},"threads":{{'
                + ",".join(f"{json.dumps(i)}:{t}" for i, t in self.threads.items())
                + '},"messages":[' + ",".join(self.messages[i] for i in self.morder)
                + '],"permissions":[' + ",".join(self.perms[i] for i in self.porder)
                + f'],"batches":{self.batches},"alwaysAllowed":{self.allowed}{extra}}}')

    def publish_thread(self, state: dict[str, Any], tid: str) -> None:
        """Apply just this thread to the mirror, retaining the order of every other message."""
        self.publish_threads(state, (tid,), live_only=False)

    def publish_threads(self, state: dict[str, Any], tids: Any, *, live_only: bool = False) -> None:
        """Apply only the specified threads to the mirror in one pass, retaining all other threads/messages."""
        if not live_only:
            self.stats_version += 1
        if not self.listeners:
            self.ready = False
            return
        raw_threads = state.get("threads")
        if not isinstance(raw_threads, dict):
            return
        tid_list = list(dict.fromkeys(str(t) for t in tids if t in raw_threads))
        if not tid_list:
            self._push_allowed(state)
            return
        if not self.ready:
            self._broadcast(self.update(state))
            return
        tid_set = set(tid_list)
        sub_msgs = _rows_of(state.get("messages"), tid_set)
        sub_perms = _rows_of(state.get("permissions"), tid_set)
        # Keep parent threads in the thread map only if needed for parentTitle lookup; compute page_state per subset.
        sub_threads = {tid: raw_threads[tid] for tid in tid_list}
        sub_state = {**state, "threads": sub_threads, "messages": sub_msgs, "permissions": sub_perms}
        page = page_state(sub_state, lazy=self.lazy, only_tid=tid_list[0] if (not self.lazy and len(tid_list) == 1) else None)
        missing = [tid for tid in tid_list if tid not in self.threads] if self.lazy else []
        # A row the page must now show but doesn't hold is new or reopened from the omitted Done tab: only the full
        # collection can tell them apart and correct both totals, as for a thread not counted yet. A Done row that
        # stays done (a pull request bound to it, a late decision, its summary) shows nowhere and changes no total.
        if any(tid not in self.done_ids or tid in page["threads"] for tid in missing):
            self._broadcast(self.update(state))
            return
        if missing:
            tid_list = [tid for tid in tid_list if tid in self.threads]
            if not tid_list:
                self._push_allowed(state)
                return
        # The batches the page holds are those of the rows it shows: a batch thread's change can change them (its
        # progress, a batch shown or not), which only the full collection tells.
        raw_batches = state.get("batches")
        if raw_batches and any(raw_threads[tid].get("batch") or tid in self.batch_tids for tid in tid_list):
            self._broadcast(self.update(state))
            return
        t_set_out: dict[str, Any] = {}
        t_del_out: list[str] = []
        msg_set_out: list[str] = []
        any_gone = False
        tc: dict[str, int] | None = None
        tc_changed = False
        msgs_by_tid: dict[str, list[dict[str, Any]]] = {}
        for m in page["messages"]:
            msgs_by_tid.setdefault(str(m.get("thread")), []).append(m)
        perms_by_tid: dict[str, list[dict[str, Any]]] = {}
        for pm in page["permissions"]:
            perms_by_tid.setdefault(str(pm.get("thread")), []).append(pm)
        perm_set_out: list[str] = []
        perms_gone = False
        for tid in tid_list:
            prev_tab = self.thread_tabs.get(tid) if (self.lazy and tid != "ORCH") else None
            t_out = page["threads"].get(tid)
            now: dict[str, str]
            ids: list[str]
            changed: list[str]
            if t_out is None:
                # Thread is omitted in lazy mode (i.e. tab == "done").
                new_tab = "done"
                if tid in self.threads:
                    self.threads.pop(tid, None)
                    t_del_out.append(tid)
                self.thread_tabs.pop(tid, None)
                if self.lazy and tid != "ORCH":
                    self.done_ids.add(tid)
                now, ids, changed = {}, [], []
            else:
                parent_tid = str(raw_threads[tid].get("reviewOf") or raw_threads[tid].get("parent") or "")
                if parent_tid and parent_tid in raw_threads and not t_out.get("parentTitle"):
                    t_out["parentTitle"] = str(raw_threads[parent_tid].get("title") or "")
                new_tab = t_out["tab"]
                self.thread_tabs[tid] = str(new_tab or "")
                t_dump = _dumps(t_out)
                if self.threads.get(tid) != t_dump:
                    self.threads[tid] = t_dump
                    t_set_out[tid] = t_out
                now, ids, changed = self._list(msgs_by_tid.get(tid, []), self.messages)
            gone = [i for i in self.morder if self.mthread.get(i) == tid and i not in now]
            if gone:
                any_gone = True
                gone_set = set(gone)
                for i in gone:
                    self.messages.pop(i, None)
                    self.mthread.pop(i, None)
                self.morder = [i for i in self.morder if i not in gone_set]
            for i in ids:
                if i not in self.messages:
                    self.morder.append(i)
            self.messages.update(now)
            self.mthread.update(dict.fromkeys(ids, tid))
            for i in changed:
                msg_set_out.append(now[i])
            pnow, pids, pchanged = self._list(perms_by_tid.get(tid, []) if t_out is not None else [], self.perms)
            pgone = [i for i in self.porder if self.pthread.get(i) == tid and i not in pnow]
            if pgone:
                perms_gone = True
                pgone_set = set(pgone)
                for i in pgone:
                    self.perms.pop(i, None)
                    self.pthread.pop(i, None)
                self.porder = [i for i in self.porder if i not in pgone_set]
            for i in pids:
                if i not in self.perms:
                    self.porder.append(i)
            self.perms.update(pnow)
            self.pthread.update(dict.fromkeys(pids, tid))
            perm_set_out.extend(pnow[i] for i in pchanged)
            if self.lazy and prev_tab and prev_tab != new_tab:
                if tc is None:
                    tc = json.loads(self.tab_counts)
                if tc.get(prev_tab, 0) > 0:
                    tc[prev_tab] -= 1
                tc[new_tab] = tc.get(new_tab, 0) + 1
                tc_changed = True
        al = _dumps(state.get("alwaysAllowed") or {})
        al_changed = al != self.allowed
        if al_changed:
            self.allowed = al
        if (not t_set_out and not t_del_out and not msg_set_out and not any_gone and not tc_changed
                and not perm_set_out and not perms_gone and not al_changed):
            return
        self.seq += 1
        parts: list[str] = [f'"seq":{self.seq}']
        if t_set_out or t_del_out:
            parts.append(
                '"threads":{"set":{'
                + ",".join(f"{json.dumps(k)}:{self.threads[k]}" for k in t_set_out)
                + '},"del":' + _dumps(t_del_out) + "}"
            )
        if msg_set_out or any_gone:
            mp = '"messages":{"set":[' + ",".join(msg_set_out) + "]"
            if any_gone:
                mp += ',"order":' + _dumps(self.morder)
            parts.append(mp + "}")
        if perm_set_out or perms_gone:
            pp = '"permissions":{"set":[' + ",".join(perm_set_out) + "]"
            if perms_gone:
                pp += ',"order":' + _dumps(self.porder)
            parts.append(pp + "}")
        if al_changed:
            parts.append(f'"alwaysAllowed":{al}')
        if tc_changed and tc is not None:
            self.tab_counts = _dumps(tc)
            parts.append(f'"tabCounts":{self.tab_counts}')
        self._broadcast("{" + ",".join(parts) + "}")


    def _push_allowed(self, state: dict[str, Any]) -> None:
        """A one-thread push that has no row to send still carries a change of the standing grants."""
        al = _dumps(state.get("alwaysAllowed") or {})
        if al != self.allowed:
            self.allowed = al
            self.seq += 1
            self._broadcast("{" + f'"seq":{self.seq},"alwaysAllowed":{al}' + "}")

    def publish(self, state: dict[str, Any], *, live_only: bool = False) -> None:
        """After a change (store.save_and_push, under store.lock): what changed goes to every open page."""
        if not live_only:
            self.stats_version += 1
        if not self.listeners and not self.ready:
            return
        if not self.listeners:                   # nobody listens: the mirror waits for the next page to connect
            self.ready = False
            return
        self._broadcast(self.update(state))

    def has(self, q: queue.Queue[str]) -> bool:
        with self._listeners_lock:
            return q in self.listeners

    def _broadcast(self, upd: str) -> None:
        if upd:
            with self._listeners_lock:
                listeners = list(self.listeners)
            for q in listeners:
                try:
                    if isinstance(q, queue.Queue):
                        q.put_nowait(upd)
                    else:  # Older listeners registered directly through store.listeners
                        q.put(upd, block=False)
                except queue.Full:
                    self.unsubscribe(q)  # EventSource reconnects with a fresh snapshot

    def subscribe(self, state: dict[str, Any]) -> queue.Queue[str]:
        """A page connects under store.lock. A mirror that is ready is current: every save since it was built went
        through publish()/publish_threads() while pages listened (with nobody listening they mark it not ready), so the
        page gets it as it is, without rebuilding the whole page state (hundreds of ms under the lock on a big board,
        on every page open and every reconnect). Otherwise it is built first, and existing subscribers get the change."""
        if not self.ready:
            self._broadcast(self.update(state))
        q: queue.Queue[str] = queue.Queue(maxsize=BACKLOG)
        q.put_nowait(self.full())
        with self._listeners_lock:
            self.listeners.append(q)
        return q

    def resync(self, q: queue.Queue[str]) -> None:
        """A page too far behind (under store.lock): its waiting updates are dropped, the whole page state replaces them."""
        while True:
            try:
                q.get_nowait()
            except queue.Empty:
                break
        q.put(self.full())

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._listeners_lock:
            if q in self.listeners:
                self.listeners.remove(q)


feed = Feed(lazy=True)
