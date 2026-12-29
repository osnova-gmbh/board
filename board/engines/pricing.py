"""API list-price estimates and provenance helpers for agent engines.

Pure data and arithmetic: imports only engine capability metadata from board/engines/caps.py and nothing from the rest
of the board. Codex and Antigravity run on subscriptions (their figures are API-equivalent value, never a bill); only
Pi is metered per token. A model with no known price is unpriced (None), never $0."""
from datetime import UTC, datetime
from typing import Any

from .caps import ANTIGRAVITY, CAPS, CODEX, caps_of

# USD per million tokens: fresh input, cached input (read), output. First substring match wins, so list specific names first.
PRICES: tuple[tuple[str, dict[str, float]], ...] = (
    ("gpt-5-mini", {"in": 0.25, "cr": 0.025, "out": 2.0}),
    ("gpt-5-nano", {"in": 0.05, "cr": 0.005, "out": 0.4}),
    ("gpt-5", {"in": 1.25, "cr": 0.125, "out": 10.0}),
    ("codex", {"in": 1.25, "cr": 0.125, "out": 10.0}),
    ("gemini-2.5-flash", {"in": 0.30, "cr": 0.03, "out": 2.5}),
    ("gemini-2.5-pro", {"in": 1.25, "cr": 0.31, "out": 10.0}),
    ("gemini-3", {"in": 2.0, "cr": 0.2, "out": 12.0}),
    ("gemini", {"in": 1.25, "cr": 0.31, "out": 10.0}),
)

# API list prices per million tokens for Claude log lines whose model usage carries no costUSD of its own.
# A cache write is priced as input: x1.25 for the 5-minute cache, x2 for the 1-hour one.
CLAUDE_PRICES: dict[str, dict[str, float]] = {
    "fable": {"in": 8.0, "out": 40.0, "cache_read": 0.2},
    "opus": {"in": 4.0, "out": 20.0, "cache_read": 0.2},
    "sonnet": {"in": 2.0, "out": 10.0, "cache_read": 0.1},
    "haiku": {"in": 0.10, "out": 0.50, "cache_read": 0.01},
}


def count(v: Any) -> int:
    """A token counter read from untrusted JSON: a non-negative int. Booleans, NaN/inf, negatives, text that is not a
    whole number and every other type are 0, never a crash and never a negative delta."""
    if isinstance(v, bool):
        return 0
    if isinstance(v, int):
        return max(0, v)
    if isinstance(v, float):
        return max(0, int(v)) if v == v and abs(v) != float("inf") else 0
    if isinstance(v, str):
        try:
            return max(0, int(v.strip()))
        except ValueError:
            return 0
    return 0


def reported(v: Any) -> bool:
    """Whether a counter is a real number a log reported (0 included): exactly what count() reads as itself, so never
    null, a bool, NaN/inf, a negative or text that is not a whole number."""
    if isinstance(v, bool):
        return False
    if isinstance(v, int):
        return v >= 0
    if isinstance(v, float):
        return v == v and 0 <= v < float("inf")
    if isinstance(v, str):
        try:
            return int(v.strip()) >= 0
        except ValueError:
            return False
    return False


def estimate(model: str, n_in: int, n_cw: int, n_out: int, n_cr: int) -> float | None:
    """API-equivalent USD for fresh input, cache writes (priced as input), output and cache reads; None for an unpriced model.
    Reasoning/thought tokens are part of the output count and are not added again."""
    m = str(model or "").lower().rsplit("/", 1)[-1]
    p = next((v for k, v in PRICES if k in m), None)
    if not p:
        return None
    n_in, n_cw, n_out, n_cr = count(n_in), count(n_cw), count(n_out), count(n_cr)
    return round((n_in * p["in"] + n_cw * p["in"] + n_out * p["out"] + n_cr * p["cr"]) / 1e6, 6)


def usage_usd(model: str, u: dict[str, Any]) -> float | None:
    """What one model's usage cost at API list prices: its own costUSD, else from its tokens and CLAUDE_PRICES."""
    cost = u.get("costUSD")
    if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost == cost and 0 <= cost < float("inf"):
        return float(cost)
    p = next((v for k, v in CLAUDE_PRICES.items() if k in str(model).lower()), None)
    if not p:
        return None
    tok = lambda k: float(count(u.get(k)))
    cw = tok("cacheCreationInputTokens")
    w1h = min(tok("cacheCreationEphemeral1hInputTokens"), cw)   # the 1-hour share can never exceed all cache writes
    w5m = cw - w1h
    return (tok("inputTokens") * p["in"] + tok("outputTokens") * p["out"] + tok("cacheReadInputTokens") * p["cache_read"]
            + w5m * p["in"] * 1.25 + w1h * p["in"] * 2) / 1e6


def usd_by_model(mu: Any) -> dict[str, float]:
    out: dict[str, float] = {}
    for m, u in (mu or {}).items() if isinstance(mu, dict) else ():
        v = usage_usd(m, u) if isinstance(u, dict) else None
        if v is not None:
            out[m] = out.get(m, 0.0) + v
    return out


# Antigravity's legacy fallback is kept apart from its own model's list price.
ENGINE_DEFAULTS: dict[str, str] = {ANTIGRAVITY: "gemini"}
FALLBACK_SOURCE = "engine default list price"
CODEX_PRICE_VERSION = "2026-12-26"
LEGACY_FALLBACK = "historical fallback"
FALLBACK_PRICES: set[str] = {FALLBACK_SOURCE, LEGACY_FALLBACK}
# Published API rates, USD per million fresh input, cached input and output.
# Long context doubles input and cache reads, and prices output at 1.5x.
CODEX_STANDARD: dict[str, tuple[float, float, float]] = {
    "gpt-6.3-astra": (8.0, 0.4, 40.0),
    "gpt-6.2-astra": (8.0, 0.4, 40.0),
    "gpt-6.2-sol": (2.0, 0.1, 10.0),
    "gpt-6.1-sol": (2.0, 0.1, 10.0),
    "gpt-6.1-terra": (1.0, 0.05, 5.0),
    "gpt-6-luna": (0.1, 0.01, 0.5),
}
CODEX_ULTRAFAST_PROMO = {"gpt-6.2-astra", "gpt-6.2-sol"}
ULTRAFAST_PROMO_END = datetime(2027, 3, 1, 8, tzinfo=UTC).timestamp()
CODEX_GPT5 = {"gpt-5", "gpt-5-mini", "gpt-5-nano"}
TIERS = {"normal", "priority", "ultrafast"}


def codex_price(model: str, tier: str, at: float, counts: tuple[int, int, int, int], *, single_call: bool) -> tuple[float | None, str]:
    """API-equivalent comparison at the requested tier and observed per-call context."""
    n_in, n_cw, n_out, n_cr = (count(n) for n in counts)
    counts = (n_in, n_cw, n_out, n_cr)
    if model in CODEX_GPT5 and tier == "normal":
        return estimate(model, *counts), "list price"
    if not model or (model == "gpt-5.5-codex" and tier in ("", "normal")):
        return estimate("gpt-5", *counts), FALLBACK_SOURCE
    if model not in CODEX_STANDARD or tier not in TIERS or n_cw or not single_call:
        return None, "unpriced"
    multiplier = 1
    if tier == "priority":
        multiplier = 2
    elif tier == "ultrafast":
        if model == "gpt-6.1-sol":
            multiplier = 6
        elif model in CODEX_ULTRAFAST_PROMO and at:
            multiplier = 3 if at < ULTRAFAST_PROMO_END else 6
        else:
            return None, "unpriced"
    fresh, cached, output = CODEX_STANDARD[model]
    if n_in + n_cr > 272_000:
        fresh, cached, output = fresh * 2, cached * 2, output * 1.5
    return multiplier * (n_in * fresh + n_cr * cached + n_out * output) / 1e6, "list price"


def estimate_for(engine: str, model: str, n_in: int, n_cw: int, n_out: int, n_cr: int) -> tuple[float | None, str]:
    """(USD, price source): the model's own list price, else the engine's default model's, else (None, "")."""
    if engine == CODEX:
        return codex_price(model, "normal", 0, (n_in, n_cw, n_out, n_cr), single_call=False)
    usd = estimate(model, n_in, n_cw, n_out, n_cr)
    if usd is not None:
        return usd, "list price"
    default = ENGINE_DEFAULTS.get(str(engine or "").lower())
    if default:
        return estimate(default, n_in, n_cw, n_out, n_cr), FALLBACK_SOURCE
    return None, ""


def billing_mode(paid: bool) -> str:
    """'metered' for a pay-per-token engine (Pi), 'subscription' for the others: their estimate is API-equivalent value."""
    return "metered" if paid else "subscription"


def tag(paid: bool) -> dict[str, Any]:
    mode = billing_mode(paid)
    return {"billing": mode, "spend_kind": "billed estimate" if paid else "API-equivalent value, not billed"}


def price_source(engine: str, model: str, component: dict[str, Any]) -> str:
    source = component.get("priceSource")
    if source:
        return str(source)
    if not isinstance(component.get("usd"), (int, float)):
        return "unpriced"
    if engine == CODEX:
        return "list price" if model in CODEX_GPT5 else LEGACY_FALLBACK
    return "billed estimate" if engine in CAPS and caps_of(engine).paid else "API-equivalent estimate"


def known_price(parts: dict[str, float]) -> float | None:
    known = [v for k, v in parts.items() if k not in FALLBACK_PRICES]
    return round(sum(known), 6) if known else None
