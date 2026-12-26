"""API list-price estimates for the engines whose CLI reports tokens but no dollars (Codex, Antigravity).

These are what the same tokens would cost on the provider's pay-per-token API: an equivalent value, never a bill. Codex
and Antigravity run on a subscription; only Pi is billed per token. A model with no price here is unpriced (None),
never $0. Pure data and arithmetic: it imports only the engine names from board/engines/caps.py."""
from datetime import UTC, datetime
from typing import Any
from .engines.caps import ANTIGRAVITY, CODEX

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


def estimate(model: str, n_in: int, n_cw: int, n_out: int, n_cr: int) -> float | None:
    """API-equivalent USD for fresh input, cache writes (priced as input), output and cache reads; None for an unpriced model.
    Reasoning/thought tokens are part of the output count and are not added again."""
    m = str(model or "").lower().rsplit("/", 1)[-1]
    p = next((v for k, v in PRICES if k in m), None)
    if not p:
        return None
    return round((n_in * p["in"] + n_cw * p["in"] + n_out * p["out"] + n_cr * p["cr"]) / 1e6, 6)


# Antigravity's legacy fallback is kept apart from its own model's list price.
ENGINE_DEFAULTS: dict[str, str] = {ANTIGRAVITY: "gemini"}
FALLBACK_SOURCE = "engine default list price"
CODEX_PRICE_VERSION = "2026-12-26"
LEGACY_FALLBACK = "historical fallback"
# Published API rates, USD per million fresh input, cached input and output.
# Long context doubles input and cache reads, and prices output at 1.5x.
CODEX_STANDARD = {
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
    n_in, n_cw, n_out, n_cr = counts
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
