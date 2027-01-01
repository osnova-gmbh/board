"""History built-in plugin: the conversation-history surface of Board behind one core-shipped plugin.

It owns four things and owns them by delegation, so ``/api/context/index`` and ``/api/context/conversation/<id>`` keep
answering exactly as before from ``board/context_layer.py`` and ``board/conv_links.py``:

* conversation history queries (``conversation``: one bounded, newest-first, credential-scrubbed page),
* lazy conversation links (``link``: the one prompt line that names an origin conversation, never its text),
* the ``index.md`` context layer (``index``: the whole file or one section, and ``index-line`` for a prompt),
* compaction triggers (``compaction``: would a boundary or pre-idle compaction fire for a thread, and why).

Strictly lazy: importing this module loads only ``board.plugins``; ``conv_links``, ``context_layer``, ``compaction``
(and through them the store and threads) are imported inside the action that needs them. The plugin keeps no state,
starts no thread, and ``tick`` does nothing, so it never blocks and is safe to call from any thread."""
from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

from ..plugins import BasePlugin, PluginContext, PluginManifest

ACTIONS = ("conversation", "link", "index", "index-line", "compaction")


def _text(params: Mapping[str, Any], key: str) -> str:
    raw = params.get(key)
    if raw is None:
        return ""
    if not isinstance(raw, (str, int)) or isinstance(raw, bool):
        raise ValueError(f"{key} must be a string")
    return str(raw).strip()


class HistoryPlugin(BasePlugin):
    """Conversation history queries, lazy conversation links, the index.md context layer and compaction triggers."""

    manifest = PluginManifest(
        id="history",
        name="History",
        version="1.0.0",
        description="Conversation history queries, lazy conversation links, the index.md context layer and compaction triggers",
        default_enabled=True,
        tick_interval_s=3600.0,
        capabilities=("conversation_history", "context_index", "compaction"),
        source="builtin",
        tier="core",
    )

    def tick(self, ctx: PluginContext, now: float) -> dict[str, Any]:
        return {"ok": True}                              # nothing runs in the background: every call is on demand

    def status(self, ctx: PluginContext) -> dict[str, Any]:
        return {"ok": True, "actions": list(ACTIONS)}

    def card(self, ctx: PluginContext) -> dict[str, Any]:
        return {
            "pluginId": self.manifest.id,
            "title": self.manifest.name,
            "status": "ok",
            "headline": "History, context index and compaction triggers are served on demand",
            "details": ["GET /api/context/index", "GET /api/context/conversation/<id>"],
            "actions": [],
            "updatedAt": None,
        }

    def handle_action(self, ctx: PluginContext, action: str, params: Mapping[str, Any]) -> dict[str, Any]:
        if action == "conversation":
            from .. import conv_links
            conv = _text(params, "id")
            if not conv:
                raise ValueError("id is required")
            limit = params.get("limit", conv_links.LIMIT_DEFAULT)
            return conv_links.fetch_conversation(conv, turn_id=_text(params, "turn"), limit=limit,
                                                 before=_text(params, "before"))
        if action == "link":
            from .. import conv_links
            found = self._thread(_text(params, "thread"))
            return {"line": conv_links.prompt_note(found[0], found[1])}
        if action == "index":
            from .. import context_layer
            return context_layer.read_index(section=_text(params, "section"))
        if action == "index-line":
            from .. import context_layer
            found = self._thread(_text(params, "thread"))
            return {"line": context_layer.prompt_line(found[0], found[1])}
        if action == "compaction":
            return self._compaction(params)
        raise ValueError(f"unknown history action: {action}")

    @staticmethod
    def _thread(thread_id: str) -> tuple[str, dict[str, Any]]:
        from .. import conv_links
        if not thread_id:
            raise ValueError("thread is required")
        found = conv_links.resolve_conversation_target(thread_id)     # a copy, taken under the store lock and released
        if found is None:
            raise LookupError("no such thread")
        return found

    def _compaction(self, params: Mapping[str, Any]) -> dict[str, Any]:
        from .. import compaction
        tid, thread = self._thread(_text(params, "thread"))
        now = time.time()
        has_queued = bool(params.get("has_queued"))
        cfg = compaction.settings(thread)
        boundary, why_boundary = compaction.should_compact_boundary(
            tid, thread, context_tokens=int(thread.get("lastContextTokens") or 0), now_s=now,
            has_queued=has_queued, cfg=cfg)
        pre_idle, why_pre_idle = compaction.should_compact_pre_idle(
            tid, thread, now_s=now, has_queued=has_queued, busy=bool(params.get("busy")), cfg=cfg)
        return {"thread": tid, "boundary": {"compact": boundary, "reason": why_boundary},
                "preIdle": {"compact": pre_idle, "reason": why_pre_idle}}
