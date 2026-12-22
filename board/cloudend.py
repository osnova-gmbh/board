"""A Claude cloud thread's session that goes on after the board's own run of it ended.

The board watches a cloud turn through a local run (cloud_runner.py); the turn itself works in the thread's claude.ai
session. When that run ends without the turn's result (it broke off, went silent, or a stop was not confirmed in the
session), the session can go on working with nobody watching: 22 Dec, such a session went on for about 30 minutes
after its thread was stopped and marked done, pushed commits and opened a pull request.

So every stop and every done reaches the session itself, also when no run of the thread is going:
  loose()         the session id of a thread whose session may still work with no run watching it (else "")
  end()           send the stop order into such a session (once: a confirmed send is recorded on the thread)
  census_end()    a refusal census saw a done or stopped thread's session working: it gets the stop too
  report_queued() a message queued to a cloud thread whose run ended and that the board will not start (the thread
                  is done, or its cloud request is unresolved) is reported once, never kept without a word
Only the thread's own session id (its cloudSid) is ever sent to: nothing goes to a session of another thread."""
import threading
from typing import Any

from . import cloud, engines, status, store

# how a finished message says its cloud turn may still be working in the session
_ENDED = ("brokeOff", "stalled")
_sending: set[tuple[str, str]] = set()
_sending_lock = threading.Lock()


def _claude_sid(t: dict[str, Any]) -> str:
    if not t.get("cloud") or cloud.provider(t) != engines.CLAUDE:
        return ""
    return str(t.get("cloudSid") or "")


def _last_run(tid: str) -> dict[str, Any] | None:
    """The thread's latest finished turn (no review: a review runs in a session of its own). Under the lock."""
    for m in reversed(store.state["messages"]):
        if m.get("thread") == tid and not m.get("review") and m.get("state") in ("answered", "failed", "stopped"):
            return m
    return None


def _without_result(m: dict[str, Any]) -> bool:
    if m.get("state") == "stopped":
        return not m.get("remoteCancelConfirmed")
    return any(m.get(k) for k in _ENDED)


def loose(tid: str, t: dict[str, Any]) -> str:
    """The Claude cloud session of a thread with no run going whose last turn ended without its result, or whose
    cloud request is unresolved: it may still be working. "" when there is none, or the stop already reached it after
    that turn ended. Under the lock."""
    sid = _claude_sid(t)
    if not sid or tid in store.procs or t.get("run") == "running":
        return ""
    last = _last_run(tid) or {}
    if not status.cloud_blocked(t) and not (last and _without_result(last)):
        return ""
    mark = t.get("cloudStopped")
    stopped: dict[str, Any] = mark if isinstance(mark, dict) else {}
    ended_at = store.ts(last.get("answeredAt") or last.get("at"))
    if stopped.get("session") == sid and store.ts(stopped.get("at")) >= ended_at:
        return ""
    return sid


def send(tid: str, sid: str, by: str = "user") -> bool:
    """Send the stop into the session (cloud.stop_session) and, once it took it, record that on the thread. Without
    the lock; one send per session at a time."""
    key = (tid, sid)
    with _sending_lock:
        if key in _sending:
            return False
        _sending.add(key)
    try:
        ok = cloud.stop_session(tid, sid, by)
    finally:
        with _sending_lock:
            _sending.discard(key)
    if ok:
        with store.lock:
            t = store.state["threads"].get(tid)
            if t is not None and str(t.get("cloudSid") or "") == sid:
                t["cloudStopped"] = {"session": sid, "at": store.now(), "by": by}
        store.save_and_push()
    return ok


def start_send(tid: str, sid: str, by: str = "user") -> None:
    threading.Thread(target=send, args=(tid, sid, by), daemon=True, name=f"cloud-stop-{tid}").start()


def end(tid: str, by: str = "user") -> bool:
    """A stop or a done of a thread whose run is not going: its loose session (if any) gets the stop order at once.
    True when a send was started. Without the lock."""
    with store.lock:
        t = store.state["threads"].get(tid)
        sid = loose(tid, t) if t is not None and tid != "ORCH" else ""
    if sid:
        start_send(tid, sid, by)
    return bool(sid)


def census_end(census: dict[str, Any]) -> list[str]:
    """The threads whose session a refusal census saw working although the thread is done or stopped (held with stop)
    and no run of it is going: each gets the stop in its own session. Matched by the session id, never by name alone.
    Without the lock."""
    found: list[tuple[str, str]] = []
    with store.lock:
        threads = store.state["threads"]
        by_sid = {_claude_sid(t): tid for tid, t in threads.items() if isinstance(t, dict) and _claude_sid(t)}
        for s in census.get("sessions") or []:
            if not isinstance(s, dict) or s.get("state") != "working":
                continue
            tid = by_sid.get(str(s.get("session") or "")) or ""
            t = threads.get(tid)
            if not tid or not t or tid in store.procs or t.get("run") == "running":
                continue
            hold = t.get("hold") if isinstance(t.get("hold"), dict) else {}
            if t.get("status") == "done" or hold.get("stop"):
                found.append((tid, _claude_sid(t)))
    for tid, sid in found:
        store.log_decision({"thread": tid, "decision": "cloud-session-outlived", "source": "census", "session": sid,
                            "message": "its cloud session was still working with no run of the board: stopped"})
        start_send(tid, sid, "census")
    return [tid for tid, _ in found]


def _undeliverable(tid: str, t: dict[str, Any]) -> str:
    if t.get("status") == "done":
        return f"{tid} is done and its run has ended: the message was not sent to its cloud session"
    if status.cloud_blocked(t):
        return ("its cloud request is unresolved, so the board sends no new turn to the session until the request "
                "is settled: " + str(t.get("needs") or "")[:200])
    return ""


def report_queued(older_than_s: float = 0) -> list[str]:
    """Report once each message queued to a Claude cloud thread whose run has ended and that the board will not start
    (see _undeliverable). A done thread's message fails with the reason (the thread's log shows it); an unresolved
    request's message stays queued, marked, for the observer or the user to settle. The message ids. Without the lock."""
    import time
    cutoff = time.time() - older_than_s
    out: list[tuple[str, str, str, bool]] = []
    with store.lock:
        threads = store.state["threads"]
        for m in store.state["messages"]:
            if m.get("state") != "queued" or m.get("undeliverable") or store.ts(m.get("at")) > cutoff:
                continue
            tid = str(m.get("thread") or "")
            t = threads.get(tid)
            if not t or tid == "ORCH" or not _claude_sid(t) or tid in store.procs or t.get("run") == "running":
                continue
            p = str(m.get("principal") or "")
            if t.get("status") == "done" and (p == "user" or p.startswith("supervisor:")):
                continue                     # an order reopens the thread: the queue sweep starts it
            why = _undeliverable(tid, t)
            if not why:
                continue
            m["undeliverable"] = why
            failed = t.get("status") == "done"
            if failed:
                m.update(state="failed", answeredAt=store.now(), answer="not delivered: " + why)
            out.append((tid, str(m.get("id") or ""), why, failed))
    for tid, mid, why, failed in out:
        store.log_decision({"thread": tid, "decision": "queued-undeliverable", "source": "rule", "message": why,
                            "ref": mid, "kept": not failed})
    if out:
        store.save_and_push()
    return [mid for _, mid, _, _ in out]
