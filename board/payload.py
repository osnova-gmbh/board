"""What the page receives: GET /api/state, and the live updates of GET /api/events. Not the whole state.

state.json keeps every message of every thread (9.7 MB, 1636 messages on 11 Dec), and every change sent all of it to
every open page. The page shows per thread what its view shows without asking for more (the user, 11 Dec: "only the
last message with the state ... the rest only if I click on it, which I almost never do"):
  - the thread's latest answer and every message after it (the answer's buttons, "sent ✓", what waits)
  - every message still waiting or running (queued, running, steering, pending)
  - the orchestrator's chat: its last ORCH_KEEP messages as well (its panel is a conversation)
threads[id].olderCount says how many of a thread's messages are left out; GET /api/messages?thread=<id> (thread_view)
gives all of them, with the thread's permissions, when the user asks for earlier messages.
Permissions: the waiting and deciding ones, and the "no answer" ones of the messages that are sent (each is said
under the message it was tried in); threads[id].autoAllowed counts the steps "always allow" let through.
A finished run's live text is left out (the page shows it only while the run goes and its summary is written).

Live updates send only what changed (Feed): the page gets the whole page state once when it connects
({"full": true, ...}), then per change {"threads": {"set": {id: thread}, "del": [ids]}, "messages": {"set": [...],
"order": [ids]}, "permissions": {...}, "alwaysAllowed": {...}, "looking": {...} or null}, each part only when something
in it changed; "order" comes when entries came, went or moved. "looking" is the thread the user has open on the board
(board/looking.py: its id, how it was opened, when, and its title), for the orchestrator's chat in its own window. The
page applies every update in order (applyPush in static/board.js).
"""
from __future__ import annotations

import json
import queue
import time
from typing import Any

from . import effective, looking

ORCH_KEEP = 20
ACTIVE = ("queued", "running", "steering", "pending")
KEYS = ("threads", "messages", "permissions", "alwaysAllowed", "looking")    # the parts of the state the page reads
BACKLOG = 200            # a page this many updates behind gets the whole page state again instead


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
    ms = [m for m in messages if m.get("thread") == tid and m.get("state") != "deleted"]
    last = max((i for i, m in enumerate(ms) if m.get("answer")), default=-1)
    return any(str(m.get("text") or "").strip() == text.strip() and (i > last or m.get("state") in ACTIVE)
               for i, m in enumerate(ms))


def rounds_of(state: dict[str, Any]) -> dict[str, Any]:
    r: dict[str, Any] = state.get("orchRounds") or {}
    r = r if isinstance(r, dict) else {}
    return {"on": r.get("on") is not False, "every_min": r.get("every_min") or 15,
            "last": r.get("last") if isinstance(r.get("last"), dict) else None}


def effective_of(tid: str, t: dict[str, Any], msgs: list[dict[str, Any]], card: bool, threads: dict[str, Any]) -> dict[str, str]:
    """The thread's effective state for the page (board/effective.py). Under the lock."""
    from . import store                     # late: the store imports this module
    if t.get("status") == "done":           # decided before any fact is read (effective_state): 400 of 520 threads
        return effective.effective_state(tid, t, time.time()).as_dict()
    return effective.effective_state(tid, t, time.time(), effective.facts_of(tid, t, msgs, card, threads, store.procs)).as_dict()


def page_state(state: dict[str, Any]) -> dict[str, Any]:
    """The page's state (see the module's note). Call with store.lock held."""
    by: dict[str, list[dict[str, Any]]] = {}
    for m in state.get("messages") or []:
        if isinstance(m, dict) and m.get("state") != "deleted":
            by.setdefault(str(m.get("thread")), []).append(m)
    sent: set[int] = set()
    first: dict[str, str] = {}              # per thread: when its first message the page gets was sent or started
    older: dict[str, int] = {}
    for tid, ms in by.items():
        idx = kept(ms, tid)
        older[tid] = len(ms) - len(idx)
        sent.update(id(ms[i]) for i in idx)
        if idx:
            m0 = ms[idx[0]]
            first[tid] = str(m0.get("startedAt") or m0.get("at") or "")
    auto: dict[str, int] = {}
    perms = []
    for p in state.get("permissions") or []:
        if not isinstance(p, dict):
            continue
        tid = str(p.get("thread"))
        if p.get("auto") and p.get("by") not in ("your no", "no answer"):
            auto[tid] = auto.get(tid, 0) + 1
        if p.get("state") in ("waiting", "deciding") or (p.get("by") == "no answer" and str(p.get("at") or "") >= first.get(tid, "~")):
            perms.append(p)
    from . import bulk                               # here: bulk reads the store, which imports this module
    active = {tid for tid, ms in by.items() if any(m.get("state") in ACTIVE for m in ms)}
    one_click = bulk.flags(state, perms, active)      # who only waits for "accept as done", or for a merge
    threads = {tid: dict(t, olderCount=older.get(tid, 0), autoAllowed=auto.get(tid, 0), **one_click.get(tid, {}))
               for tid, t in (state.get("threads") or {}).items()}
    asking = {str(p.get("thread")) for p in perms if p.get("state") in ("waiting", "deciding")}
    for tid, t in threads.items():          # where each thread stands, in one value (board/effective.py): read-only
        t["effective"] = effective_of(tid, t, by.get(tid, []), tid in asking, threads)
    if "ORCH" in threads:                   # the review round's setting and last result: ORCH's panel and the menu
        threads["ORCH"]["rounds"] = rounds_of(state)
    return {"threads": threads,
            "messages": [_msg(m) for m in state.get("messages") or [] if isinstance(m, dict) and id(m) in sent],
            "permissions": perms,
            "alwaysAllowed": state.get("alwaysAllowed") or {},
            "looking": looking.view(state)}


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
        self.morder: list[str] = []
        self.mthread: dict[str, str] = {}      # message id -> its thread, for update_threads
        self.perms: dict[str, str] = {}
        self.porder: list[str] = []
        self.pthread: dict[str, str] = {}      # permission id -> its thread, for update_threads
        self.allowed = "{}"
        self.looking = "null"
        self.seq = 0
        self.ready = False
        self.listeners: list[queue.Queue[str]] = []
        # a full update built outside the lock (publish_from) is from a moment that may be older than what the mirror
        # took meanwhile: each look at the state gets a number, and the mirror knows the number of its last full update
        # and of each thread's last update of its own (update_threads). Older parts are not applied over newer ones.
        self.tick = 0
        self.full_at = 0
        self.part_at: dict[str, int] = {}
        self.joining = 0                        # pages being connected (subscribe_from): they count as listening
        self._dumped: dict[str, dict[str, tuple[dict[str, Any], str]]] = {}   # the last build's entries and their JSON

    def _next(self) -> int:
        self.tick += 1
        return self.tick

    def _list(self, kind: str, items: list[dict[str, Any]]) -> tuple[dict[str, str], list[str], dict[str, str]]:
        """Each entry's JSON by its key, the keys in order, each key's thread. A message or permission equal to the one
        the last build dumped keeps its JSON (nothing changes their lists or dicts in place: they are replaced)."""
        now: dict[str, str] = {}
        ids: list[str] = []
        owner: dict[str, str] = {}
        cache = self._dumped.get(kind) or {}
        kept: dict[str, tuple[dict[str, Any], str]] = {}
        for x in items:
            i = str(x.get("id"))
            if i in now:                         # an id twice: the second one gets its own key, so nothing is lost
                i = f"{i}#{len(ids)}"
            hit = cache.get(i)
            txt = hit[1] if hit is not None and hit[0] == x else _dumps(x)
            kept[i] = (dict(x), txt)            # a copy: in the synchronous build x is the live entry
            now[i] = txt
            ids.append(i)
            owner[i] = str(x.get("thread"))
        self._dumped[kind] = kept
        return now, ids, owner

    def texts(self, page: dict[str, Any]) -> dict[str, Any]:
        """The page state as the JSON of each part: the slow half of an update, done outside the lock when it can."""
        mnow, mids, mown = self._list("m", page["messages"])
        pnow, pids, pown = self._list("p", page["permissions"])
        return {"threads": {tid: _dumps(t) for tid, t in page["threads"].items()}, "messages": (mnow, mids, mown),
                "permissions": (pnow, pids, pown), "alwaysAllowed": _dumps(page["alwaysAllowed"]),
                "looking": _dumps(page["looking"])}

    def update(self, state: dict[str, Any]) -> str:
        """Bring the mirror up to date; the update for the pages ("" when nothing they get changed)."""
        return self.apply(self.texts(page_state(state)), self._next())

    def apply(self, tx: dict[str, Any], at: int) -> str:
        """Bring the mirror up to the page state of moment `at` (its texts); the update for the pages. Under the lock. A
        full update newer than this one was applied already: nothing. A thread updated on its own after `at` keeps what
        the mirror has of it (its row and its messages)."""
        if at < self.full_at:
            return ""
        keep = {tid for tid, n in self.part_at.items() if n > at}
        self.full_at = at
        self.part_at = {tid: n for tid, n in self.part_at.items() if n > at}
        out: list[str] = []
        th = dict(tx["threads"])
        for tid in keep:
            if tid in self.threads:
                th[tid] = self.threads[tid]
        tset = [i for i, txt in th.items() if self.threads.get(i) != txt]
        tdel = [i for i in self.threads if i not in th]
        if tset or tdel:
            out.append('"threads":{"set":{' + ",".join(f"{json.dumps(i)}:{th[i]}" for i in tset) + '},"del":' + _dumps(tdel) + "}")
        self.threads = th
        mnow, mids, mown = self._kept(keep, tx["messages"], self.messages, self.morder, self.mthread)
        pnow, pids, pown = self._kept(keep, tx["permissions"], self.perms, self.porder, self.pthread)
        for key, (now, ids) in (("messages", (mnow, mids)), ("permissions", (pnow, pids))):
            seen, order = (self.messages, self.morder) if key == "messages" else (self.perms, self.porder)
            changed = [i for i in ids if seen.get(i) != now[i]]
            if changed or ids != order:
                part = f'"{key}":{{"set":[' + ",".join(now[i] for i in changed) + "]"
                if ids[:len(order)] != order:     # not only added at the end: entries went or moved
                    part += ',"order":' + _dumps(ids)
                out.append(part + "}")
            if key == "messages":
                self.messages, self.morder, self.mthread = now, ids, dict(mown)
            else:
                self.perms, self.porder, self.pthread = now, ids, dict(pown)
        al = tx["alwaysAllowed"]
        if al != self.allowed:
            out.append(f'"alwaysAllowed":{al}')
            self.allowed = al
        lk = tx["looking"]
        if lk != self.looking:
            out.append(f'"looking":{lk}')
            self.looking = lk
        self.ready = True
        if not out:
            return ""
        self.seq += 1
        return "{" + f'"seq":{self.seq},' + ",".join(out) + "}"

    @staticmethod
    def _kept(keep: set[str], part: tuple[dict[str, str], list[str], dict[str, str]], had: dict[str, str],
              order: list[str], owner: dict[str, str]) -> tuple[dict[str, str], list[str], dict[str, str]]:
        """A full update's messages or permissions, with those of the threads in keep as the mirror has them."""
        now, ids, own = part
        if not keep:
            return now, ids, own
        ids = [i for i in ids if own.get(i) not in keep] + [i for i in order if owner.get(i) in keep]
        now = {i: (had[i] if owner.get(i) in keep and i in had else now[i]) for i in ids}
        own = {i: (owner[i] if owner.get(i) in keep and i in owner else own[i]) for i in ids}
        return now, ids, own

    def publish_from(self, lock: Any, snap: Any) -> None:
        """The running board's full update (store's pusher thread): a snapshot of the state under the lock, the page
        state and its JSON built outside it, the comparison with what the pages have under it again. Requests only wait
        for the snapshot and the comparison, a few ms, not for the whole build."""
        with lock:
            if not self.listeners and not self.joining:
                self.ready = False               # nobody listens: the mirror waits for the next page to connect
                return
            state, at = snap(), self._next()
        tx = self.texts(page_state(state))
        with lock:
            upd = self.apply(tx, at)
            if upd:
                for q in list(self.listeners):
                    q.put(upd)

    def subscribe_from(self, lock: Any, snap: Any) -> queue.Queue[str]:
        """A page connects to the running board: the whole page state as the mirror holds it, then each update. When the
        mirror is not up (no page was open) it is built from a snapshot outside the lock, as publish_from does."""
        q: queue.Queue[str] = queue.Queue()
        with lock:
            if self.ready and self.listeners:
                q.put(self.full())
                self.listeners.append(q)
                return q
            self.joining += 1
            state, at = snap(), self._next()
        try:
            tx = self.texts(page_state(state))
        except Exception:
            with lock:
                self.joining -= 1
            raise
        with lock:
            self.joining -= 1
            upd = self.apply(tx, at)
            if upd:
                for other in list(self.listeners):
                    other.put(upd)
            q.put(self.full())
            self.listeners.append(q)
        return q

    def update_threads(self, state: dict[str, Any], only: set[str]) -> str:
        """Bring the mirror up to date for these threads alone (a message sent to one: store.push_now); "" when nothing they
        show changed (their rows, messages and cards). What the pages have of every other thread and of the always-allowed
        list is not looked at: page_state over 450 threads and 3000 messages took 0.15-0.25 s, with the lock held, on every send. The
        next full update (every other change) brings in whatever else changed meanwhile. Entries that came are put at the
        end of the order; entries that went (the orchestrator keeps its last 20) are taken out of it."""
        at = self._next()
        for tid in only:
            self.part_at[tid] = at
        by: dict[str, list[dict[str, Any]]] = {tid: [] for tid in only}
        for m in state.get("messages") or []:
            if isinstance(m, dict) and m.get("state") != "deleted" and str(m.get("thread")) in by:
                by[str(m.get("thread"))].append(m)
        out: list[str] = []
        tset: dict[str, str] = {}
        items: list[dict[str, Any]] = []
        first: dict[str, str] = {}
        for tid, ms in by.items():
            t = (state.get("threads") or {}).get(tid)
            if not isinstance(t, dict):
                continue
            idx = kept(ms, tid)
            items += [ms[i] for i in idx]
            if idx:
                first[tid] = str(ms[idx[0]].get("startedAt") or ms[idx[0]].get("at") or "")
            auto = sum(1 for p in state.get("permissions") or [] if isinstance(p, dict) and str(p.get("thread")) == tid
                       and p.get("auto") and p.get("by") not in ("your no", "no answer"))
            page = dict(t, olderCount=len(ms) - len(idx), autoAllowed=auto)
            card = any(isinstance(p, dict) and str(p.get("thread")) == tid and p.get("state") in ("waiting", "deciding")
                       for p in state.get("permissions") or [])
            page["effective"] = effective_of(tid, t, ms, card, state.get("threads") or {})
            if tid == "ORCH":
                page["rounds"] = rounds_of(state)
            txt = _dumps(page)
            if self.threads.get(tid) != txt:
                tset[tid] = self.threads[tid] = txt
        if tset:
            out.append('"threads":{"set":{' + ",".join(f"{json.dumps(i)}:{txt}" for i, txt in tset.items()) + '},"del":[]}')
        order = {id(m): n for n, m in enumerate(state.get("messages") or [])}
        items.sort(key=lambda m: order.get(id(m), 0))                # the state's own order, as page_state has it
        now: dict[str, str] = {}
        changed: list[str] = []
        for x in items:
            i = str(x.get("id"))
            if i in now:
                i = f"{i}#{len(now)}"
            now[i] = _dumps(x)
            self.mthread[i] = str(x.get("thread"))
            if self.messages.get(i) != now[i]:
                changed.append(i)
        gone = {i for i in self.morder if self.mthread.get(i) in only and i not in now}
        self.morder = [i for i in self.morder if i not in gone] + [i for i in now if i not in self.messages]
        for i in gone:
            self.messages.pop(i, None)
            self.mthread.pop(i, None)
        self.messages.update(now)
        if changed or gone:
            part = '"messages":{"set":[' + ",".join(now[i] for i in changed) + "]"
            if gone:
                part += ',"order":' + _dumps(self.morder)
            out.append(part + "}")
        # their cards, by page_state's rule: waiting or deciding, and the "no answer" ones of the messages the page has
        pnow: dict[str, str] = {}
        for p in state.get("permissions") or []:
            tid = str(p.get("thread")) if isinstance(p, dict) else ""
            if tid in by and (p.get("state") in ("waiting", "deciding")
                              or (p.get("by") == "no answer" and str(p.get("at") or "") >= first.get(tid, "~"))):
                i = str(p.get("id"))
                i = i if i not in pnow else f"{i}#{len(pnow)}"
                pnow[i] = _dumps(p)
                self.pthread[i] = tid
        pchanged = [i for i in pnow if self.perms.get(i) != pnow[i]]
        pgone = {i for i in self.porder if self.pthread.get(i) in only and i not in pnow}
        if pchanged or pgone:
            self.porder = [i for i in self.porder if i not in pgone] + [i for i in pnow if i not in self.perms]
            for i in pgone:
                self.perms.pop(i, None)
                self.pthread.pop(i, None)
            self.perms.update(pnow)
            part = '"permissions":{"set":[' + ",".join(pnow[i] for i in pchanged) + "]"
            if pgone:
                part += ',"order":' + _dumps(self.porder)
            out.append(part + "}")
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
                + f'],"alwaysAllowed":{self.allowed},"looking":{self.looking}}}')

    def publish(self, state: dict[str, Any], only: set[str] | None = None) -> None:
        """After a change (store.save_and_push, under store.lock): what changed goes to every open page. only: it
        happened in these threads (store.push_now): the cheaper update_threads."""
        if not self.listeners and not self.joining and not self.ready:
            return
        if not self.listeners and not self.joining:   # nobody listens: the mirror waits for the next page to connect
            self.ready = False
            return
        upd = self.update_threads(state, only) if only is not None and self.ready else self.update(state)
        if upd:
            for q in list(self.listeners):
                q.put(upd)

    def subscribe(self, state: dict[str, Any]) -> queue.Queue[str]:
        """A page connects (under store.lock): its queue starts with the whole page state, then each update."""
        if not self.ready or not self.listeners:
            self.update(state)
        else:
            upd = self.update(state)             # what changed since the last update goes to the others first
            if upd:
                for other in list(self.listeners):
                    other.put(upd)
        q: queue.Queue[str] = queue.Queue()
        q.put(self.full())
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
        if q in self.listeners:
            self.listeners.remove(q)


feed = Feed()
