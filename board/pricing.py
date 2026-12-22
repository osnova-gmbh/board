"""API list-price estimates for the engines whose CLI reports tokens but no dollars (Codex, Antigravity).

These are what the same tokens would cost on the provider's pay-per-token API: an equivalent value, never a bill. Codex
and Antigravity run on a subscription; only Pi is billed per token. A model with no price here is unpriced (None),
never $0. Pure data and arithmetic: it imports only the engine names from board/engines/caps.py."""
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


# What a Codex or Antigravity run is priced at when its own model has no price (a resumed Codex run whose model key is
# empty, or a model newer than this list): the engine's default model. Named apart from the model's own price, so the
# figure stays an estimate of an estimate and the reader can tell.
ENGINE_DEFAULTS: dict[str, str] = {CODEX: "gpt-5", ANTIGRAVITY: "gemini"}
FALLBACK_SOURCE = "engine default list price"


def estimate_for(engine: str, model: str, n_in: int, n_cw: int, n_out: int, n_cr: int) -> tuple[float | None, str]:
    """(USD, price source): the model's own list price, else the engine's default model's, else (None, "")."""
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
