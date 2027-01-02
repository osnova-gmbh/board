"""Links from a thread to the orchestrator conversation that made it, fetched on demand.

A thread an orchestrator creates records which orchestrator conversation (and which turn of it) spawned it:
parent_orch_conversation_id and parent_orch_turn_id (capture_parent_origin). The thread's prompt gets one line that
names them and says where the rest lives (prompt_note); the conversation itself is never put in a prompt. Whoever needs
more asks GET /api/context/conversation/<id> (fetch_conversation), which reads Board's own persisted history
(threads.history_page: the messages table, the archives, the session files) in bounded pages, with credentials scrubbed.

Scoped orchestrators (board/multi_orch.py) keep their turns in the same messages list, under their own orch_id
(record_orch_turn), so they persist in board.db like every thread's."""
import base64
import copy
import json
import re
import time
import uuid
from collections.abc import Mapping
from typing import Any

from . import config, store, threads

ID_MAX = 128
_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")
SESSION_KEYS = ("ccid", "codex_sid", "pi_sid", "agy_sid")
LIMIT_DEFAULT, LIMIT_MAX = 20, 50
FIELD_MAX = 8000                 # one message field, in characters
SCAN_MAX = 2000                  # messages read to find a turn or count the total
ORIGIN_FIELDS = ("parent_orch_conversation_id", "parent_orch_turn_id")
_SECRETS = re.compile(
    r"(?i)(?:\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"
    r"|\bsk-[A-Za-z0-9_-]{16,}"
    r"|\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}"
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"
    r"|\bxox[abprs]-[A-Za-z0-9-]{10,}"
    r"|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"
    r"|\b(?:password|passwd|secret|api[_-]?key|token)\s*[=:]\s*[^\s\"',;]{6,})")
REDACTED = "<secret>"


def clean_id(value: Any, field: str = "id") -> str:
    """The id as a string, "" when absent; ValueError naming the field when it is not a safe id."""
    if value in (None, ""):
        return ""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    value = value.strip()
    if len(value) > ID_MAX or not _ID_RE.fullmatch(value):
        raise ValueError(f"{field} is at most {ID_MAX} letters, digits and _ . : -")
    return value


def scrub(text: Any) -> str:
    return _SECRETS.sub(REDACTED, str(text or ""))


def _session_of(t: Mapping[str, Any]) -> str:
    for key in SESSION_KEYS:
        v = t.get(key)
        if isinstance(v, str) and _ID_RE.fullmatch(v) and len(v) <= ID_MAX:
            return v
    return ""


def _scoped_id(caller: str) -> str:
    """The orch_id when caller is an active scoped orchestrator's id, else ""."""
    rec = (store.state.get("orchestrators") or {}).get(caller)
    return caller if isinstance(rec, dict) and rec.get("role") == "batch" and _ID_RE.fullmatch(caller) else ""


def _turn_of(thread_id: str) -> str:
    """The id of the turn now running in that conversation, else its latest one that is not deleted."""
    mine = [m for m in store.state["messages"] if isinstance(m, dict) and m.get("thread") == thread_id
            and m.get("state") != "deleted" and isinstance(m.get("id"), str)]
    running = [m for m in mine if m.get("state") in ("running", "steering")]
    pick = (running or mine)[-1:] or [{}]
    return pick[0].get("id", "") if _ID_RE.fullmatch(str(pick[0].get("id", ""))) else ""


def capture_parent_origin(caller: str, body: Mapping[str, Any], *, lane: str = "") -> dict[str, str]:
    """{"parent_orch_conversation_id": ..., "parent_orch_turn_id": ...} for a thread now made: what the request names,
    else (caller ORCH or a scoped orchestrator) the caller's own conversation and its running turn. {} when neither."""
    conv = clean_id(body.get("parent_orch_conversation_id"), "parent_orch_conversation_id")
    turn = clean_id(body.get("parent_orch_turn_id"), "parent_orch_turn_id")
    if turn and not conv:
        raise ValueError("parent_orch_turn_id needs parent_orch_conversation_id")
    if not conv:
        with store.lock:
            scoped = _scoped_id(caller)
            if caller == "ORCH" or scoped:
                thread_id = scoped or "ORCH"
                t = {} if scoped else store.state["threads"].get("ORCH") or {}
                conv = scoped or _session_of(t) or (clean_id(t.get("uuid")) if t.get("uuid") else "") or "ORCH"
                turn = _turn_of(thread_id)
    out = {}
    if conv:
        out["parent_orch_conversation_id"] = conv
    if turn:
        out["parent_orch_turn_id"] = turn
    return out


def prompt_note(tid: str, t: Mapping[str, Any]) -> str:
    """One line for a thread's prompt: the orchestrator conversation that made it, and how to fetch it. Never its text."""
    conv = str(t.get("parent_orch_conversation_id") or "")
    if tid == "ORCH" or not conv or not _ID_RE.fullmatch(conv):
        return ""
    turn = str(t.get("parent_orch_turn_id") or "")
    turn = turn if _ID_RE.fullmatch(turn) else ""
    url = f"http://127.0.0.1:{config.PORT}/api/context/conversation/{conv}" + (f"?turn={turn}" if turn else "")
    return (f"Origin: orchestrator conversation parent_orch_conversation_id={conv}"
            + (f" parent_orch_turn_id={turn}" if turn else "")
            + f" (not preloaded; read it only if you need more context: GET {url} or "
              f"`python -I scripts/relay.py context-conversation {conv}" + (f" --turn {turn}" if turn else "") + "`).")


def resolve_conversation_target(conv_id: str) -> tuple[str, dict[str, Any]] | None:
    """(the id its messages carry, a copy of its thread or orchestrator record) for a thread id, displayId, uuid, session
    id (current or old) or a scoped orch_id; None when nothing has that id."""
    conv_id = str(conv_id or "").strip()
    if not conv_id or len(conv_id) > ID_MAX:
        return None
    with store.lock:
        all_threads = store.state["threads"]
        t = all_threads.get(conv_id) or all_threads.get(conv_id.upper())
        if isinstance(t, dict):
            return str(t["id"]) if t.get("id") else conv_id, copy.deepcopy(t)
        for tid, t in all_threads.items():
            if not isinstance(t, dict):
                continue
            if conv_id in (t.get("displayId"), t.get("uuid"), *[t.get(k) for k in SESSION_KEYS], *(t.get("oldCcids") or [])):
                return str(tid), copy.deepcopy(t)
        rec = (store.state.get("orchestrators") or {}).get(conv_id)
        if isinstance(rec, dict) and rec.get("role") == "batch":
            return conv_id, {"id": conv_id, "scopedOrch": True, "orch": copy.deepcopy(rec)}
    return None


def agent_may_read(who: str, conv_id: str) -> bool:
    """An agent run reads only the orchestrator conversation its thread links to (parent_orch_conversation_id) or its
    own thread; the orchestrators (ORCH, its intake run, a scoped orchestrator) read any conversation they route."""
    from . import intake
    with store.lock:
        orchs = store.state.get("orchestrators") or {}
        mine = store.state["threads"].get(who)
        parent = str(mine.get("parent_orch_conversation_id") or "") if isinstance(mine, dict) else ""
    if who in ("ORCH", intake.LANE) or isinstance(orchs.get(who), dict):
        return True
    wanted = resolve_conversation_target(conv_id)
    if wanted is None:
        return False
    allowed = {who}
    if parent and (linked := resolve_conversation_target(parent)) is not None:
        allowed.add(linked[0])
    return wanted[0] in allowed


def _key(m: Mapping[str, Any]) -> tuple[str, str]:
    return str(m.get("at", "")), str(m["id"])


def _cursor(m: Mapping[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(_key(m)).encode()).decode()


def _boundary(before: str) -> tuple[str, str] | None:
    if not before:
        return None
    try:
        got = tuple(json.loads(base64.urlsafe_b64decode(before.encode())))
        if len(got) != 2 or not all(isinstance(x, str) for x in got):
            raise ValueError
        return got                                   # type: ignore[return-value]
    except Exception as ex:
        raise ValueError("invalid history cursor") from ex


def _events_as_messages(orch: Mapping[str, Any], thread_id: str) -> list[dict[str, Any]]:
    """A scoped orchestrator's routed events (its inbox) as read-only entries."""
    out = []
    for i, e in enumerate(orch.get("pending_events") or []):
        if not isinstance(e, dict):
            continue
        at = e.get("at")
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(at))) if isinstance(at, (int, float)) else str(orch.get("created_at") or "")
        out.append({"id": f"event:{thread_id}:{i}", "thread": thread_id, "at": stamp, "principal": "board",
                    "state": "event", "text": f"{e.get('thread', '')} {e.get('decision', '')}: {e.get('line', '')}",
                    "summary": str(e.get("detail") or "")})
    return out


def _compact(m: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"id": str(m.get("id") or "")}
    for k in ("at", "answeredAt", "principal", "state", "text", "summary", "answer"):
        v = m.get(k)
        s = scrub(v)
        out[k] = s[:FIELD_MAX] + ("…[cut]" if len(s) > FIELD_MAX else "")
    return out


def fetch_conversation(conv_id: str, *, turn_id: str = "", limit: int = LIMIT_DEFAULT, before: str = "") -> dict[str, Any]:
    """One bounded, newest-first page of a conversation from Board's persisted history, with credentials scrubbed.
    LookupError: nothing has that id. ValueError: a bad limit, turn or cursor."""
    found = resolve_conversation_target(conv_id)
    if found is None:
        raise LookupError("no such conversation")
    try:
        limit = max(1, min(LIMIT_MAX, int(limit)))
    except (TypeError, ValueError) as ex:
        raise ValueError("limit is a number") from ex
    turn_id = clean_id(turn_id, "turn")
    boundary = _boundary(before)
    thread_id, t = found
    records: list[dict[str, Any]] = []
    cursor = ""
    while len(records) < SCAN_MAX:
        page = threads.history_page({**t, "id": thread_id}, cursor, 100)
        records.extend(page["messages"])
        cursor = page["next"] or ""
        if not cursor:
            break
    if t.get("scopedOrch"):
        records = sorted([*records, *_events_as_messages(t["orch"], thread_id)], key=_key, reverse=True)
    total = len(records)
    start = 0
    if turn_id:
        idx = next((i for i, m in enumerate(records) if str(m.get("id")) == turn_id), -1)
        if idx < 0:
            raise LookupError("no such turn in this conversation")
        start = max(0, idx - limit // 2)
    elif boundary is not None:
        records = [m for m in records if _key(m) < boundary]
    chosen = records[start:start + limit]
    more = records[start + limit:]
    return {"conversation_id": conv_id, "thread_id": thread_id, "turn_id": turn_id, "total": total,
            "returned": len(chosen), "truncated": bool(more), "messages": [_compact(m) for m in chosen],
            "next": _cursor(chosen[-1]) if more and chosen else None}


def record_orch_turn(orch_id: str, text: str, answer: str = "", *, principal: str = "orchestrator",
                     meta: dict[str, Any] | None = None) -> dict[str, Any]:
    """Keep one turn of an orchestrator conversation (base ORCH or a scoped orchestrator) in the messages list, which
    board.db stores; the turn is finished (nothing runs it). ValueError: no such orchestrator."""
    with store.lock:
        rec = (store.state.get("orchestrators") or {}).get(orch_id)
        if orch_id == "ORCH" or (isinstance(rec, dict) and rec.get("role") == "batch"):
            thread_id = orch_id
        elif isinstance(rec, dict) and rec.get("role") == "base":
            thread_id = "ORCH"
        else:
            raise ValueError("no such orchestrator")
        now = store.now()
        msg: dict[str, Any] = {"id": uuid.uuid4().hex[:10], "thread": thread_id, "at": now, "state": "answered",
                               "principal": principal, "text": str(text or "")[:FIELD_MAX * 2],
                               "answer": str(answer or ""), "answeredAt": now, "summary": "",
                               **{k: v for k, v in (meta or {}).items() if k not in ("id", "thread", "state")}}
        store.state["messages"].append(msg)
        saved = copy.deepcopy(msg)
    store.save_and_push()
    return saved
