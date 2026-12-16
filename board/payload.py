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
from dataclasses import asdict
from typing import Any

from . import stops

ORCH_KEEP = 20
ACTIVE = ("queued", "running", "steering", "pending", "held", "intake")
KEYS = ("threads", "messages", "permissions", "alwaysAllowed", "batches")    # the parts of the state the page reads
# Internal backend bookkeeping on threads that the browser never reads (saves ~280 KB on large boards).
THREAD_INTERNAL = frozenset({"reviewSeen", "reviewFix", "reviewRecheck", "reviewOk", "compactions"})
BACKLOG = 200            # a stalled page reconnects for a fresh snapshot after this many updates


def needs_live(m: dict[str, Any]) -> bool:
    """The page shows a message's live text while its run goes and while its answer waits for a summary."""
    return m.get("state") in ("running", "steering", "intake") or (
        m.get("state") == "answered" and m.get("summary") is None and not m.get("summaryError"))


def _msg(m: dict[str, Any]) -> dict[str, Any]:
    return m if "live" not in m or needs_live(m) else {k: v for k, v in m.items() if k != "live"}


def kept(msgs: list[dict[str, Any]], tid: str) -> list[int]:
    """Indexes (into msgs, one thread's messages in order, deleted ones left out) of those the page gets."""
    last = max((i for i, m in enumerate(msgs) if m.get("answer")), default=len(msgs) - 1)
    keep = {i for i, m in enumerate(msgs) if i >= last or m.get("state") in ACTIVE}
    if tid == "ORCH":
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


def page_state(state: dict[str, Any]) -> dict[str, Any]:
    """The page's state (see the module's note). Call with store.lock held."""
    from . import status
    raw = state.get("threads")
    raw_threads = {k: t for k, t in raw.items() if isinstance(t, dict)} if isinstance(raw, dict) else {}
    messages = state.get("messages")
    messages = messages if isinstance(messages, list) else []
    by: dict[str, list[dict[str, Any]]] = {}
    for m in messages:
        if isinstance(m, dict) and m.get("state") != "deleted":
            by.setdefault(str(m.get("thread")), []).append(m)
    sent: set[int] = set()
    first: dict[str, str] = {}              # per thread: when its first message the page gets was sent or started
    older: dict[str, int] = {}
    done_last: dict[str, str] = {}          # done threads lazy-load messages; keep latest message time for sort/updated
    for tid, ms in by.items():
        t = raw_threads.get(tid) or {}
        if t.get("status") == "done" and tid != "ORCH":
            idx = [i for i, m in enumerate(ms) if m.get("state") in ACTIVE]
            if not idx and ms:
                done_last[tid] = max((str(m.get(k) or "") for m in ms for k in ("at", "startedAt", "answeredAt")), default="")
        else:
            idx = kept(ms, tid)
        older[tid] = len(ms) - len(idx)
        sent.update(id(ms[i]) for i in idx)
        if idx:
            m0 = ms[idx[0]]
            first[tid] = str(m0.get("startedAt") or m0.get("at") or "")
    auto: dict[str, int] = {}
    perms = []
    permissions = state.get("permissions")
    for p in permissions if isinstance(permissions, list) else []:
        if not isinstance(p, dict):
            continue
        tid = str(p.get("thread"))
        if p.get("auto") and p.get("by") not in ("your no", "no answer"):
            auto[tid] = auto.get(tid, 0) + 1
        if p.get("state") in ("waiting", "deciding") or (p.get("by") == "no answer" and str(p.get("at") or "") >= first.get(tid, "~")):
            perms.append(p)
    now = time.time()
    cards = {str(p.get("thread")) for p in perms if p.get("state") == "waiting"}
    threads: dict[str, dict[str, Any]] = {}
    for tid, t in raw_threads.items():
        nt = {k: v for k, v in t.items() if k not in THREAD_INTERNAL}
        # Classify the same projected messages the live page receives. Closed threads
        # omit old answers; their missing summaries must not make the API say working.
        visible = [m for m in by.get(tid, []) if id(m) in sent]
        nt["tab"] = status.board_tab(t, visible, perms)
        # T606 owns the tab; the stop projection is observational only.
        runnable = {"running", "steering", "intake"}
        if not t.get("startWhen") and not t.get("hold") and not t.get("held"):
            runnable.add("queued")
        facts = stops.Facts(running=t.get("run") == "running", deciding=status.deciding(t),
                            summarizing=bool(t.get("needAfterSummary")),
                            queued=any(m.get("state") in runnable for m in by.get(tid, [])), permission=tid in cards)
        nt["effective"] = asdict(stops.effective_state(t, now, facts))
        nt["olderCount"] = older.get(tid, 0)
        nt["autoAllowed"] = auto.get(tid, 0)
        if tid in done_last and done_last[tid] > str(nt.get("updated") or ""):
            nt["updated"] = done_last[tid]
        threads[tid] = nt
    if "ORCH" in threads:                   # the review round's setting and last result: ORCH's panel and the menu
        r: dict[str, Any] = state.get("orchRounds") or {}
        r = r if isinstance(r, dict) else {}
        threads["ORCH"]["rounds"] = {"on": r.get("on") is not False, "every_min": r.get("every_min") or 15,
                                     "last": r.get("last") if isinstance(r.get("last"), dict) else None}
    return {"threads": threads,
            "messages": [_msg(m) for m in messages if isinstance(m, dict) and id(m) in sent],
            "permissions": perms,
            "batches": state.get("batches") if isinstance(state.get("batches"), dict) else {},
            "alwaysAllowed": state.get("alwaysAllowed") or {}}


def thread_view(state: dict[str, Any], tid: str) -> dict[str, Any]:
    """GET /api/messages?thread=<id>: all of a thread's messages (deleted ones left out) and its permissions."""
    return {"thread": tid,
            "messages": [_msg(m) for m in state.get("messages") or []
                         if isinstance(m, dict) and m.get("thread") == tid and m.get("state") != "deleted"],
            "permissions": [p for p in state.get("permissions") or [] if isinstance(p, dict) and p.get("thread") == tid]}


def _dumps(x: Any) -> str:
    return json.dumps(x, separators=(",", ":"))


class Feed:
    """The live updates: what the pages last got (each entry's JSON), and the open pages' queues. Used under store.lock."""

    def __init__(self) -> None:
        self.threads: dict[str, str] = {}
        self.messages: dict[str, str] = {}
        self.mthread: dict[str, str] = {}
        self.morder: list[str] = []
        self.perms: dict[str, str] = {}
        self.porder: list[str] = []
        self.allowed = "{}"
        self.batches = "{}"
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

    def update(self, state: dict[str, Any]) -> str:
        """Bring the mirror up to date; the update for the pages ("" when nothing they get changed)."""
        page = page_state(state)
        out: list[str] = []
        th = {tid: _dumps(t) for tid, t in page["threads"].items()}
        tset = [i for i, txt in th.items() if self.threads.get(i) != txt]
        tdel = [i for i in self.threads if i not in th]
        if tset or tdel:
            out.append('"threads":{"set":{' + ",".join(f"{json.dumps(i)}:{th[i]}" for i in tset) + '},"del":' + _dumps(tdel) + "}")
        self.threads = th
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
        al = _dumps(page["alwaysAllowed"])
        if al != self.allowed:
            out.append(f'"alwaysAllowed":{al}')
            self.allowed = al
        batches = _dumps(page["batches"])
        if batches != self.batches:
            out.append(f'"batches":{batches}')
            self.batches = batches
        self.ready = True
        if not out:
            return ""
        self.seq += 1
        return "{" + f'"seq":{self.seq},' + ",".join(out) + "}"

    def full(self) -> str:
        """The whole page state as the mirror holds it."""
        return ("{" + f'"full":true,"seq":{self.seq},"threads":{{'
                + ",".join(f"{json.dumps(i)}:{t}" for i, t in self.threads.items())
                + '},"messages":[' + ",".join(self.messages[i] for i in self.morder)
                + '],"permissions":[' + ",".join(self.perms[i] for i in self.porder)
                + f'],"batches":{self.batches},"alwaysAllowed":{self.allowed}}}')

    def publish_thread(self, state: dict[str, Any], tid: str) -> None:
        """Apply just this thread to the mirror, retaining the order of every other message."""
        self.stats_version += 1
        if not self.listeners:
            self.ready = False
            return
        page = page_state({**state, "threads": {tid: state["threads"][tid]},
                           "messages": [m for m in state["messages"] if m.get("thread") == tid]})
        thread = page["threads"][tid]
        self.threads[tid] = _dumps(thread)
        now, ids, changed = self._list(page["messages"], self.messages)
        gone = [i for i in self.morder if self.mthread.get(i) == tid and i not in now]
        for i in gone:
            self.messages.pop(i)
            self.mthread.pop(i)
            self.morder.remove(i)
        self.morder.extend(i for i in ids if i not in self.messages)
        self.messages.update(now)
        self.mthread.update(dict.fromkeys(ids, tid))
        self.seq += 1
        self._broadcast(_dumps({"seq": self.seq, "threads": {"set": {tid: thread}, "del": []},
                                "messages": {"set": [json.loads(now[i]) for i in changed],
                                             **({"order": self.morder} if gone else {})}}))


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
        """A page connects under store.lock. Bring existing subscribers up to date first."""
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


feed = Feed()
