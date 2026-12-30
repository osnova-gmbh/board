"""Persisted per-turn Result Cards (cards-and-capabilities.md).

Every completed thread turn can produce a compact, typed ResultCard stored in
SQLite (`result_cards` table in board.db) alongside raw turn logs. Cards keep
signal separated from internal kitchen transcripts and expose deterministic
capabilities (up to 6 actions with left-hand gaming keybindings A/S/D/Z/X/C).
"""
from __future__ import annotations

import logging
import re
import uuid
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import db, store, textrules

CARD_KINDS = ("turn_result", "escalation", "review", "probe", "failure", "paused", "digest")
CARD_STATUSES = ("open", "settled", "superseded", "dismissed")
SETTLE_STATUSES = ("settled", "dismissed")
MAX_ACTIONS = 6
KEYBINDINGS = ("A", "S", "D", "Z", "X", "C")

_PR_URL_RE = re.compile(r"https?://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")
_META_LINE_RE = re.compile(r"^\s*[*-]*\s*(?:OPTION|GOAL REACHED|CHECKPOINT|OUTCOME)\s*:", re.I)

CardKind = Literal["turn_result", "escalation", "review", "probe", "failure", "paused", "digest"]
CardStatus = Literal["open", "settled", "superseded", "dismissed"]


class CardAlreadySettledError(RuntimeError):
    """Raised when attempting to settle a card that is no longer open."""

    def __init__(self, card_id: str, status: str, card: dict[str, Any]) -> None:
        super().__init__(f"result card {card_id} is already {status}")
        self.card_id = card_id
        self.status = status
        self.card = card


class CardArtifact(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: str
    label: str
    ref: str

    @field_validator("kind", "label", "ref")
    @classmethod
    def _strip_bounded(cls, value: str) -> str:
        return " ".join(str(value or "").split())[:300]


class CardAction(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    label: str
    text: str = ""
    kind: str = "action"
    rec: bool = False
    key: str = ""

    @field_validator("id")
    @classmethod
    def _valid_id(cls, value: str) -> str:
        cleaned = re.sub(r"[^A-Za-z0-9._:-]+", "_", str(value or "").strip())[:64]
        if not cleaned:
            raise ValueError("action id must not be empty")
        return cleaned

    @field_validator("label")
    @classmethod
    def _valid_label(cls, value: str) -> str:
        cleaned = " ".join(str(value or "").split())[:80]
        if not cleaned:
            raise ValueError("action label must not be empty")
        return cleaned


class CardSettlement(BaseModel):
    model_config = ConfigDict(extra="ignore")

    action_id: str
    actor: str
    note: str = ""
    at: str

    @field_validator("action_id", "actor")
    @classmethod
    def _non_empty(cls, value: str) -> str:
        cleaned = " ".join(str(value or "").split())[:120]
        if not cleaned:
            raise ValueError("settlement field must not be empty")
        return cleaned

    @field_validator("note")
    @classmethod
    def _trim_note(cls, value: str) -> str:
        return " ".join(str(value or "").split())[:500]


class ResultCard(BaseModel):
    model_config = ConfigDict(extra="ignore")

    card_id: str
    thread_id: str
    turn_id: str
    kind: CardKind = "turn_result"
    title: str
    summary: str = ""
    status: CardStatus = "open"
    artifacts: list[CardArtifact] = Field(default_factory=list)
    actions: list[CardAction] = Field(default_factory=list)
    created_at: str
    settled_at: str | None = None
    settlement: CardSettlement | None = None

    @field_validator("title")
    @classmethod
    def _trim_title(cls, value: str) -> str:
        cleaned = " ".join(str(value or "").split())[:120]
        return cleaned or "Turn update"

    @field_validator("summary")
    @classmethod
    def _trim_summary(cls, value: str) -> str:
        return str(value or "").strip()[:1200]

    @field_validator("actions")
    @classmethod
    def _cap_actions(cls, value: list[CardAction]) -> list[CardAction]:
        capped = value[:MAX_ACTIONS]
        out: list[CardAction] = []
        for idx, act in enumerate(capped):
            key = act.key or (KEYBINDINGS[idx] if idx < len(KEYBINDINGS) else "")
            out.append(act.model_copy(update={"key": key}))
        return out


def card_id_for_turn(thread_id: str, turn_id: str) -> str:
    """Deterministic card_id for a (thread_id, turn_id) pair so summary updates enrich in place."""
    digest = uuid.uuid5(uuid.NAMESPACE_URL, f"board-result-card:{thread_id}:{turn_id}").hex[:12]
    return f"card_{digest}"


def _extract_artifacts(thread: dict[str, Any], msg: dict[str, Any]) -> list[CardArtifact]:
    artifacts: list[CardArtifact] = []
    seen: set[str] = set()

    def _add(kind: str, label: str, ref: str) -> None:
        if not ref or ref in seen:
            return
        seen.add(ref)
        artifacts.append(CardArtifact(kind=kind, label=label, ref=ref))

    pr = thread.get("pr")
    if isinstance(pr, dict) and pr.get("repo") and pr.get("number"):
        repo, num = str(pr["repo"]), str(pr["number"])
        _add("pr", f"PR #{num} ({repo})", f"https://github.com/{repo}/pull/{num}")

    corpus = "\n".join(str(x or "") for x in (msg.get("answer"), thread.get("done"), thread.get("left")))
    for repo, num in _PR_URL_RE.findall(corpus):
        _add("pr", f"PR #{num} ({repo})", f"https://github.com/{repo}/pull/{num}")
        if len(artifacts) >= 8:
            break
    return artifacts


def _extract_actions(thread: dict[str, Any], msg: dict[str, Any], summ: dict[str, Any] | None) -> list[CardAction]:
    raw_opts: list[dict[str, Any]] = []
    if isinstance(thread.get("options"), list) and thread["options"]:
        raw_opts = [o for o in thread["options"] if isinstance(o, dict)]
    elif isinstance(summ, dict) and isinstance(summ.get("options"), list):
        raw_opts = [o for o in summ["options"] if isinstance(o, dict)]
    elif isinstance(msg.get("buttons"), list):
        raw_opts = [o for o in msg["buttons"] if isinstance(o, dict)]

    actions: list[CardAction] = []
    seen_ids: set[str] = set()
    if thread.get("complete") and thread.get("status") != "done":
        actions.append(CardAction(
            id="accept",
            label="Accept as done",
            text="Accept as done",
            kind="close",
            rec=True,
        ))
        seen_ids.add("accept")

    for idx, opt in enumerate(raw_opts):
        if len(actions) >= MAX_ACTIONS:
            break
        label = " ".join(str(opt.get("label") or "").split())[:80]
        if not label:
            continue
        slug = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")[:40] or f"opt_{idx}"
        act_id = slug
        n = 2
        while act_id in seen_ids:
            act_id = f"{slug}_{n}"
            n += 1
        seen_ids.add(act_id)
        kind = "review" if opt.get("review") else ("primary" if opt.get("rec") else "action")
        actions.append(CardAction(
            id=act_id,
            label=label,
            text=str(opt.get("text") or label)[:500],
            kind=kind,
            rec=bool(opt.get("rec")),
        ))
    return actions


_URL_USERINFO_RE = re.compile(
    r"([A-Za-z][A-Za-z0-9+.-]*://)(?:[^\s/@?#\"'<>\\]+:[^\s/?#\"'<>\\]*|:[^\s/?#\"'<>\\]+)@"
)
_TRANSIENT_NEEDS_PREFIXES = (
    "the orchestrator is deciding",
    "the board restarted while",
)


def _is_transient_needs(needs: str) -> bool:
    """True when needs is a transient board/deciding placeholder rather than a user-facing question."""
    low = " ".join(str(needs or "").split()).lower()
    if not low:
        return True
    from . import status
    if needs == status.DECIDING_NOTE or low == status.DECIDING_NOTE.lower():
        return True
    return low.startswith(_TRANSIENT_NEEDS_PREFIXES)


def _redact(text: str) -> str:
    """A card is shown to supervisors and other agents: no token, key or password an agent's text happened to carry."""
    from . import winverify
    text = _URL_USERINFO_RE.sub(r"\1[REDACTED]@", text)
    for pattern, repl in winverify.SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def _clean_summary(thread: dict[str, Any], msg: dict[str, Any], summ: dict[str, Any] | None) -> str:
    return _redact(_summary_text(thread, msg, summ))[:1200]


def _summary_text(thread: dict[str, Any], msg: dict[str, Any], summ: dict[str, Any] | None) -> str:
    if isinstance(msg.get("summary"), str) and msg["summary"].strip():
        return msg["summary"].strip()[:1200]
    parts: list[str] = []
    subtitle = " ".join(str(msg.get("subtitle") or "").split())
    if subtitle:
        parts.append(subtitle)
    done = " ".join(str((summ or {}).get("done") or thread.get("done") or "").split())
    left = " ".join(str((summ or {}).get("left") or thread.get("left") or "").split())
    needs = " ".join(str((summ or {}).get("needs") or thread.get("needs") or "").split())
    if done and not textrules.is_none(done):
        parts.append(f"Done: {textrules.short(done, 320)}")
    if left and not textrules.is_none(left):
        parts.append(f"Left: {textrules.short(left, 240)}")
    if needs and not textrules.is_none(needs) and not _is_transient_needs(needs):
        parts.append(f"Needs: {textrules.short(needs, 240)}")
    if parts:
        return "\n".join(parts)[:1200]
    answer_lines = [
        ln.strip() for ln in str(msg.get("answer") or "").splitlines()
        if ln.strip() and not _META_LINE_RE.match(ln)
    ]
    return textrules.short(" ".join(answer_lines[:4]), 600)


def _infer_kind(thread: dict[str, Any], msg: dict[str, Any]) -> CardKind:
    if thread.get("cloudPaused"):
        return "paused"
    if msg.get("state") in ("failed", "stopped"):
        return "failure"
    if msg.get("review") or thread.get("kind") == "review":
        return "review"
    if thread.get("kind") == "probe":
        return "probe"
    if thread.get("deciding"):
        return "turn_result"
    needs = str(thread.get("needs") or "").strip()
    if needs and not textrules.is_none(needs) and not _is_transient_needs(needs) and not thread.get("complete"):
        return "escalation"
    return "turn_result"


def build_from_turn(
    tid: str,
    thread: dict[str, Any],
    msg: dict[str, Any],
    summ: dict[str, Any] | None = None,
) -> ResultCard:
    """Build a bounded, typed ResultCard from a completed thread turn."""
    turn_id = str(msg.get("id") or uuid.uuid4().hex[:10])
    title_raw = (
        str(msg.get("title") or "").strip()
        or str(thread.get("title") or "").strip()
        or f"{tid} turn update"
    )
    created_at = db.utc_stamp(msg.get("answeredAt") or thread.get("updated") or store.now())
    return ResultCard(
        card_id=card_id_for_turn(tid, turn_id),
        thread_id=str(tid),
        turn_id=turn_id,
        kind=_infer_kind(thread, msg),
        title=textrules.short(_redact(title_raw), 120),
        summary=_clean_summary(thread, msg, summ),
        status="open",
        artifacts=_extract_artifacts(thread, msg),
        actions=_extract_actions(thread, msg, summ),
        created_at=created_at,
    )


def _sqlite_store() -> db.SqliteBoardStore:
    repo = store.board_store()
    if not isinstance(repo, db.SqliteBoardStore):
        raise RuntimeError("result_cards requires SqliteBoardStore")
    return repo


def persist_card(
    card: ResultCard,
    *,
    preserve_title: bool = False,
    preserve_summary: bool = False,
) -> dict[str, Any]:
    """Persist (insert or enrich) a ResultCard in SQLite and return its canonical wire dict."""
    return _sqlite_store().upsert_result_card(
        card.model_dump(mode="json"),
        preserve_title=preserve_title,
        preserve_summary=preserve_summary,
    )


def _merge_live_summary(tid: str, msg: dict[str, Any]) -> dict[str, Any]:
    """Fill missing async summary fields from the live message under store.lock to prevent stale snapshot clobber."""
    mid = msg.get("id")
    if not mid:
        return msg
    need_title = not str(msg.get("title") or "").strip()
    need_subtitle = not str(msg.get("subtitle") or "").strip()
    need_summary = not (isinstance(msg.get("summary"), str) and msg["summary"].strip())
    need_buttons = not (isinstance(msg.get("buttons"), list) and msg["buttons"])
    if not (need_title or need_subtitle or need_summary or need_buttons):
        return msg
    with store.lock:
        live = next(
            (m for m in reversed(store.state.get("messages") or ())
             if isinstance(m, dict) and m.get("id") == mid and m.get("thread") == tid),
            None,
        )
        if live is None:
            return msg
        merged = dict(msg)
        if need_title and str(live.get("title") or "").strip():
            merged["title"] = live["title"]
        if need_subtitle and str(live.get("subtitle") or "").strip():
            merged["subtitle"] = live["subtitle"]
        if need_summary and isinstance(live.get("summary"), str) and live["summary"].strip():
            merged["summary"] = live["summary"]
        if need_buttons and isinstance(live.get("buttons"), list) and live["buttons"]:
            merged["buttons"] = list(live["buttons"])
        return merged


def record_turn_card(
    tid: str,
    thread: dict[str, Any],
    msg: dict[str, Any],
    summ: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Best-effort persistence of a turn's ResultCard upon turn completion or summary enrichment."""
    if not tid or not isinstance(msg, dict) or not msg.get("id"):
        return None
    if msg.get("state") not in ("answered", "failed", "stopped"):
        return None
    try:
        fresh_msg = _merge_live_summary(tid, msg)
        has_enriched_title = bool(str(fresh_msg.get("title") or "").strip())
        has_enriched_summary = bool(isinstance(fresh_msg.get("summary"), str) and fresh_msg["summary"].strip())
        card = build_from_turn(tid, thread, fresh_msg, summ)
        return persist_card(
            card,
            preserve_title=not has_enriched_title,
            preserve_summary=not has_enriched_summary,
        )
    except Exception as exc:
        logging.getLogger(__name__).warning("record_turn_card(%s) failed: %s", tid, type(exc).__name__)
        return None


def get_card(card_id: str) -> dict[str, Any] | None:
    return _sqlite_store().get_result_card(card_id)


def list_cards(
    *,
    thread_id: str | None = None,
    status: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    if status is not None and status not in CARD_STATUSES:
        raise ValueError(f"status must be one of: {', '.join(CARD_STATUSES)}")
    return _sqlite_store().list_result_cards(thread_id=thread_id, status=status, limit=limit)


def settle_card(
    card_id: str,
    *,
    action_id: str,
    actor: str,
    note: str = "",
    status: str = "settled",
    at: str | None = None,
) -> dict[str, Any]:
    """Settle an open ResultCard by card_id.

    Raises KeyError if card_id does not exist, ValueError on invalid inputs,
    or CardAlreadySettledError if the card is already settled/dismissed.
    """
    if status not in SETTLE_STATUSES:
        raise ValueError(f"status must be one of: {', '.join(SETTLE_STATUSES)}")
    stamp = db.utc_stamp(at or store.now())
    settlement = CardSettlement(action_id=action_id, actor=actor, note=note, at=stamp)
    card, newly_settled = _sqlite_store().settle_result_card(
        card_id,
        status=status,
        settled_at=stamp,
        settlement=settlement.model_dump(mode="json"),
    )
    if card is None:
        raise KeyError(f"no such result card: {card_id}")
    if not newly_settled:
        raise CardAlreadySettledError(card_id, str(card.get("status") or "settled"), card)
    store.log_decision({
        "thread": card["thread_id"],
        "decision": "result-card-settled",
        "source": actor,
        "card_id": card_id,
        "action_id": settlement.action_id,
        "status": status,
        "note": settlement.note,
    })
    return card
