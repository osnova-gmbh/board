"""Pure stream, log, session, and command-line usage parsing for agent engines.

The implementation lives in agent_engines.usage (osnova-gmbh/agent-engines, docs/engines.md section 9): this
module re-exports it, so board modules keep importing board.engines.usage and get the very same objects. TokenCount is
the one board addition: a subclass that also keeps the latest single call's context size (context_tokens), which the
board's compaction reads and agent-engines v0.1.0 does not track."""
from typing import Any

from agent_engines.usage import (
    AGY as AGY,
    AGY_MODEL_EFFORT as AGY_MODEL_EFFORT,
    ANTIGRAVITY as ANTIGRAVITY,
    CAPS as CAPS,
    CLAUDE as CLAUDE,
    CLOUD_EFFORT as CLOUD_EFFORT,
    CODEX as CODEX,
    FALLBACK_PRICES as FALLBACK_PRICES,
    FIXTURE as FIXTURE,
    PI as PI,
    PRICES as PRICES,
    TokenCount as _TokenCount,
    UNSET as UNSET,
    agy_reported as agy_reported,
    caps_of as caps_of,
    codex_reported as codex_reported,
    codex_unreported as codex_unreported,
    difference_use as difference_use,
    events as events,
    facts_of as facts_of,
    head_facts as head_facts,
    header as header,
    inspect_codex_log as inspect_codex_log,
    known_price as known_price,
    log_tokens as log_tokens,
    missing as missing,
    price_parts as price_parts,
    price_source as price_source,
    pricing as pricing,
    primary_tokens as primary_tokens,
    resolve_own_runs as resolve_own_runs,
    run_id_of as run_id_of,
    session_delta as session_delta,
    usage_usd as usage_usd,
    _difference as _difference,
    _n as _n,
    _primary as _primary,
    _reasoning as _reasoning,
    _session_delta as _session_delta,
    _usd_by_model as _usd_by_model,
    _use_row as _use_row,
)


class TokenCount(_TokenCount):
    """agent_engines.usage.TokenCount that also keeps the active input context of the latest single model call: input +
    cache writes + cache reads (context_tokens). It reads the same lines under the same conditions the parent counts
    them, before the parent sees the line (the parent's dedupe of runner lines must not hide a line from it)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.last_context_tokens = 0

    def see(self, ev: dict[str, Any]) -> None:
        self._see_context(ev)
        super().see(ev)

    def _see_context(self, ev: dict[str, Any]) -> None:
        t = ev.get("type")
        if t == "assistant" and isinstance(ev.get("message"), dict):
            au = ev["message"].get("usage")
            if isinstance(au, dict):
                ctx = _n(au.get("input_tokens")) + _n(au.get("cache_creation_input_tokens")) + _n(au.get("cache_read_input_tokens"))
                if ctx > 0:
                    self.last_context_tokens = ctx
            return
        if t == "event_msg" and isinstance(ev.get("payload"), dict) and ev["payload"].get("type") == "token_count":
            ev = ev["payload"]
            t = "token_count"
        if t == "result" and isinstance(ev.get("usage"), dict) and self.last_context_tokens == 0:
            ru = ev["usage"]
            rctx = _n(ru.get("input_tokens")) + _n(ru.get("cache_creation_input_tokens")) + _n(ru.get("cache_read_input_tokens") or ru.get("cache_read_tokens"))
            if rctx > 0:
                self.last_context_tokens = rctx
        elif t in ("turn.completed", "token_count") and not self.seen_board_usage:
            if ev.get("source") == "board-usage":
                return
            turn = ev["turn"] if isinstance(ev.get("turn"), dict) else {}
            info = ev["info"] if isinstance(ev.get("info"), dict) else {}
            u = ev.get("usage") or turn.get("usage") or info.get("total_token_usage")
            if not isinstance(u, dict):
                return
            cached = _n(u.get("cached_input_tokens") or u.get("cachedInputTokens"))
            new_in = max(0, _n(u.get("input_tokens") or u.get("inputTokens")) - cached)
            out_tok = _n(u.get("output_tokens") or u.get("outputTokens"))
            cw = _n(u.get("cache_write_input_tokens") or u.get("cacheWriteInputTokens"))
            if not any((new_in, cached, out_tok, cw)):
                if self.engine() == CODEX and self.where == "cloud":
                    return
                if self.engine() != CODEX or self.use or not any(pricing.reported(u.get(k)) for k in ("input_tokens", "inputTokens", "output_tokens", "outputTokens")):
                    return
            last_u = info.get("last_token_usage") if isinstance(info.get("last_token_usage"), dict) else None
            if isinstance(last_u, dict):
                lctx = _n(last_u.get("input_tokens") or last_u.get("inputTokens"))
                if lctx > 0:
                    self.last_context_tokens = lctx
            elif self.last_context_tokens == 0:
                tctx = new_in + cached + cw
                if tctx > 0:
                    self.last_context_tokens = tctx
        elif t == "board.usage" and not ev.get("kind"):
            event_id = ev.get("usageEventId")
            if isinstance(event_id, str) and event_id in self.usage_events:
                return
            if ev.get("singleCall") is True or ev.get("engine") != CODEX:
                bctx = _n(ev.get("in")) + _n(ev.get("cw")) + _n(ev.get("cr"))
                if bctx > 0:
                    self.last_context_tokens = bctx

    def context_tokens(self) -> int:
        """Latest single-call active input context size (input + cache_write + cache_read) observed in this run."""
        return self.last_context_tokens
