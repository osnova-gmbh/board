"""API list-price estimates for the engines whose CLI reports tokens but no dollars (Codex, Antigravity).

These are what the same tokens would cost on the provider's pay-per-token API: an equivalent value, never a bill. Codex
and Antigravity run on a subscription; only Pi is billed per token. A model with no price here is unpriced (None),
never $0. Pure data and arithmetic: it imports nothing from the board."""
from typing import Any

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


def billing_mode(paid: bool) -> str:
    """'metered' for a pay-per-token engine (Pi), 'subscription' for the others: their estimate is API-equivalent value."""
    return "metered" if paid else "subscription"


def tag(paid: bool) -> dict[str, Any]:
    mode = billing_mode(paid)
    return {"billing": mode, "spend_kind": "billed estimate" if paid else "API-equivalent value, not billed"}
