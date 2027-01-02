"""Pluggable fast decision models: an opt-in second opinion beside the decision engine, never in its place by default.

The decision engine (board/decisions.py, the decider on Claude Sonnet or Codex) stays the one that decides. A
``DecisionModelProvider`` answers one structured choice ("which of these engine kinds fits this situation?") in
milliseconds for a fraction of the cost; the backtest (scripts/backtest_decisions.py) and the experiment engine measure
it against the logged decisions before anything routes live traffic to it.

Backends (board-settings.json ``decision_model``; missing or ``enabled: false`` means none, the engine alone):

  jev     TypeSafe's hosted Jev over HTTP (``POST <base_url>/systemone``). The situation leaves this machine, so it needs
          ``consent: true`` in the settings or ``BOARD_DECISION_MODEL_CONSENT=1``, and its API key comes from a secret
          reference (``env://TYPESAFE_API_KEY`` by default, ``akv://vault/name`` or ``file://...``) resolved through
          board.keyhole.SecretResolver. The key is held in memory only and never logged or written.
  cogit   an installed ``cogit.plugins`` entry point (for example ``cogit-decisions``) whose object has
          ``decide(request)`` or ``predict(request)``; duck-typed, Board never depends on the package.

Fail closed: any error, a missing consent or key, or an answer outside the offered options gives a result with
``error`` set and ``escalate`` true, so a caller falls back to the engine.
"""
from __future__ import annotations

import dataclasses
import importlib.metadata
import inspect
import hashlib
import json
import logging
import os
import re
import threading
import time
import urllib.parse
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any, Protocol, runtime_checkable

SETTINGS_KEY = "decision_model"
CONSENT_ENV = "BOARD_DECISION_MODEL_CONSENT"
DEFAULT_SECRET_REF = "env://TYPESAFE_API_KEY"  # noqa: S105 - a reference naming the variable, not a value
JEV_BASE_URL = "https://api.typesafe.ai/v1"
JEV_MODEL = "jev-1.13.0"
COGIT_GROUP = "cogit.plugins"
COGIT_NAMES = ("cogit-decisions", "cogit_decisions", "decisions")
MAX_SITUATION_CHARS = 6000
MAX_OPTIONS = 255
DEFAULT_MIN_CONFIDENCE = 0.55
DEFAULT_TIMEOUT_S = 20.0
JEV_USD_PER_MILLION_INPUT_TOKENS = 0.042      # TypeSafe's published input price: exact cost = input_tokens x this / 1e6

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
# Credentials an agent's answer may quote: redacted before any situation leaves the process (same shapes as
# board/conv_links.py, kept here so this module needs nothing above the core layer at import).
SECRETS = re.compile(
    r"(?i)(?:\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"
    r"|\bsk-[A-Za-z0-9_-]{16,}"
    r"|\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}"
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"
    r"|\bxox[abprs]-[A-Za-z0-9-]{10,}"
    r"|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"
    r"|\b(?:password|passwd|secret|api[_-]?key|token)\s*[=:]\s*[^\s\"',;]{6,})")
REDACTED = "<secret>"

# The engine's own kinds as a choice question (brakes.ENGINE_KINDS). The ones that stop for the user are escalations.
ENGINE_OPTIONS: dict[str, str] = {
    "continue": "the agent can do what is left on its own: send it one precise next instruction",
    "review": "the work is ready for an independent review before it is accepted",
    "ask-user": "a step the policy keeps for the user, or a question only the user can answer",
    "complete": "the goal is reached, nothing is left and nothing is asked",
    "park": "nothing can or should happen now: the thread waits for something outside",
    "pause": "stop and show the user a choice of options",
    "spawn": "a read-only probe must find a fact first",
}
ESCALATIONS = frozenset({"ask-user", "pause", "park"})
# The structured facts the board computes before its own brakes run: the same eight fields go to every arm, so Jev and
# Sonnet decide on identical evidence. A fact the board does not know is None, never guessed.
FACT_KEYS = ("closing_lines_ok", "has_pr", "pr_state", "ci_green", "review_verdict", "last_run_exit_ok", "turn_count",
             "owner_question_present")
# One short rule per option: when it applies, read against the facts above.
OPTION_RULES: dict[str, str] = {
    "continue": "the agent can finish alone; needs closing_lines_ok or a named next step, no owner_question_present",
    "review": "work is done but review_verdict is empty and a PR exists (has_pr) or the change is large",
    "ask-user": "only when owner_question_present, or the step is the user's (money, credentials, live systems)",
    "complete": "only when closing_lines_ok, no owner_question_present, and any PR is merged or ci_green",
    "park": "waiting on something outside the thread: a PR open with ci_green not yet true, a queue, a person",
    "pause": "no progress: a high turn_count with last_run_exit_ok false, or the same error again",
    "spawn": "one read-only probe must find a missing fact first",
}
INSTRUCTIONS = ("A coding agent's run just ended. Choose the board's next step for this thread, exactly one, from the "
                "criteria. Prefer continue when the agent can move the work alone; choose ask-user only for steps the "
                "user must take or decide.")


def _flag(v: Any) -> bool | None:
    if isinstance(v, bool):
        return v
    text = str(v).strip().lower() if isinstance(v, (str, int)) else ""
    return True if text in ("1", "true", "yes") else False if text in ("0", "false", "no") else None


def pre_brake_facts(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """The eight pre-brake facts with exact types (bool or None; ``pr_state`` and ``review_verdict`` text; ``turn_count``
    a non-negative int or None), always all keys, in a fixed order. Pure: the same input gives the same dict."""
    src: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    turns = src.get("turn_count")
    out: dict[str, Any] = {k: _flag(src.get(k)) for k in
                           ("closing_lines_ok", "has_pr", "ci_green", "last_run_exit_ok", "owner_question_present")}
    state, verdict = src.get("pr_state"), src.get("review_verdict")
    out["pr_state"] = state.strip().upper()[:20] if isinstance(state, str) and state.strip() else None
    out["review_verdict"] = verdict.strip().lower()[:40] if isinstance(verdict, str) else ("" if verdict is None else None)
    out["turn_count"] = turns if isinstance(turns, int) and not isinstance(turns, bool) and turns >= 0 else None
    return {k: out[k] for k in FACT_KEYS}


def redact(text: str) -> str:
    """Text with credential-shaped strings replaced by <secret>."""
    return SECRETS.sub(REDACTED, text)


def allowed_base_url(url: str) -> bool:
    """https anywhere; plain http only to a loopback host (tests), compared by parsed host, never by prefix."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return False
    if parts.username or parts.password or not host:
        return False
    return parts.scheme == "https" or (parts.scheme == "http" and host in LOOPBACK_HOSTS)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is an error: following it would send the Bearer key to wherever the redirect points."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class DecisionModelError(RuntimeError):
    """A provider that cannot answer (the message never holds a secret or the situation)."""


@dataclasses.dataclass(frozen=True)
class DecisionRequest:
    """One structured choice: the situation (plain text or a JSON-able mapping) and the options, label -> description."""

    situation: Any
    options: Mapping[str, str] = dataclasses.field(default_factory=lambda: dict(ENGINE_OPTIONS))
    instructions: str = INSTRUCTIONS
    question_id: str = "next_step"
    facts: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if not 2 <= len(self.options) <= MAX_OPTIONS:
            raise ValueError(f"a choice needs 2 to {MAX_OPTIONS} options")

    def state(self) -> Any:
        """The situation bounded for the wire: text is cut to MAX_SITUATION_CHARS, a mapping's string values too."""
        if isinstance(self.situation, Mapping):
            out = {str(k): (redact(v)[:MAX_SITUATION_CHARS] if isinstance(v, str) else v) for k, v in self.situation.items()}
        else:
            out = {"situation": redact(str(self.situation))[:MAX_SITUATION_CHARS]}
        if self.facts is not None:      # the exact structured facts plus the rules of the offered options, for every arm
            out["facts"] = pre_brake_facts(self.facts)
            out["option_rules"] = {k: OPTION_RULES[k] for k in self.options if k in OPTION_RULES}
        return out


@dataclasses.dataclass
class DecisionResult:
    """One provider's answer. ``choice`` is one of the request's option labels, or "" when it failed."""

    choice: str
    provider: str
    probabilities: dict[str, float] = dataclasses.field(default_factory=dict)
    confidence: float | None = None
    latency_s: float = 0.0
    usd: float | None = None
    model: str = ""
    escalate: bool = False
    error: str = ""

    def as_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@runtime_checkable
class DecisionModelProvider(Protocol):
    """A fast structured decision backend. ``decide`` never raises: a failure is a result with ``error`` set."""

    name: str

    def decide(self, request: DecisionRequest) -> DecisionResult: ...


def failed(provider: str, why: str, started: float | None = None, model: str = "") -> DecisionResult:
    """A fail-closed result: no choice, escalate to the engine."""
    secs = time.perf_counter() - started if started is not None else 0.0
    return DecisionResult(choice="", provider=provider, latency_s=secs, model=model, escalate=True, error=why)


def finish(provider: str, request: DecisionRequest, choice: Any, probabilities: Any, confidence: Any, started: float,
           *, usd: float | None, model: str, min_confidence: float) -> DecisionResult:
    """Check a raw answer against the request and mark a low-confidence or escalating one for the engine/user."""
    secs = time.perf_counter() - started
    probs: dict[str, float] = {}
    if isinstance(probabilities, Mapping):
        for k, v in probabilities.items():
            if str(k) in request.options and isinstance(v, (int, float)) and not isinstance(v, bool):
                probs[str(k)] = float(v)
    if not isinstance(choice, str) or choice not in request.options:
        choice = max(probs, key=lambda k: probs[k]) if probs else ""
    if not choice:
        return failed(provider, "answer is not one of the offered options", started, model)
    conf = float(confidence) if isinstance(confidence, (int, float)) and not isinstance(confidence, bool) else probs.get(choice)
    low = conf is not None and conf < min_confidence
    return DecisionResult(choice=choice, provider=provider, probabilities=probs, confidence=conf, latency_s=secs, usd=usd,
                          model=model, escalate=low or choice in ESCALATIONS)


def _number(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else None


def jev_usd(data: Any, fallback: float | None) -> float | None:
    """What one Jev call cost: the API's own ``cost_usd`` when it sends one, else the exact price of the TypeSafe
    ``usage.input_tokens`` ($0.042 per million), else the configured flat per-call price (None: unpriced)."""
    if isinstance(data, Mapping):
        usage = data.get("usage")
        exact = _number(data.get("cost_usd"))
        if exact is None and isinstance(usage, Mapping):
            exact = _number(usage.get("cost_usd"))
        if exact is not None:
            return exact
        tokens = _number(usage.get("input_tokens")) if isinstance(usage, Mapping) else None
        if tokens is not None:
            return tokens * JEV_USD_PER_MILLION_INPUT_TOKENS / 1_000_000
    return fallback


def consent_given(cfg: Mapping[str, Any], environ: Mapping[str, str] | None = None) -> bool:
    """Sending a situation off this machine needs the owner's explicit yes: settings ``consent: true`` or the env flag."""
    env = os.environ if environ is None else environ
    return cfg.get("consent") is True or str(env.get(CONSENT_ENV, "")).strip().lower() in ("1", "true", "yes")


def resolve_secret(ref: str, resolver: Any = None) -> str:
    """A secret reference's value through board.keyhole (akv/env/file). Raises DecisionModelError without the value."""
    if "://" not in ref:
        raise DecisionModelError("the API key must be a secret reference like env://NAME (plaintext keys are refused)")
    try:
        if resolver is None:
            from .keyhole import SecretResolver    # authority layer, imported only when a key is needed
            resolver = SecretResolver()
        secret = resolver.resolve(ref)
        value = secret.reveal() if hasattr(secret, "reveal") else str(secret)
    except Exception as exc:
        raise DecisionModelError(f"secret reference could not be resolved ({type(exc).__name__})") from None
    if not value or not value.strip():
        raise DecisionModelError("secret reference resolved to an empty value")
    return value.strip()


Poster = Callable[[str, bytes, Mapping[str, str], float], tuple[int, bytes]]


def _urllib_post(url: str, body: bytes, headers: Mapping[str, str], timeout: float) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")  # noqa: S310 - https or loopback only
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), b""


class JevHttpProvider:
    """TypeSafe Jev's documented wire API, stdlib only. The key is resolved lazily, at the first call."""

    name = "jev"

    def __init__(self, *, secret_ref: str = DEFAULT_SECRET_REF, consent: bool = False, model: str = JEV_MODEL,
                 base_url: str = JEV_BASE_URL, usd_per_call: float | None = None,
                 min_confidence: float = DEFAULT_MIN_CONFIDENCE, timeout_s: float = DEFAULT_TIMEOUT_S,
                 resolver: Any = None, poster: Poster | None = None) -> None:
        if not allowed_base_url(base_url):
            raise ValueError("Jev base_url must be https (plain http only on loopback, for tests)")
        self.secret_ref, self.consent, self.model = secret_ref, consent, model
        self.base_url = base_url.rstrip("/")
        self.usd_per_call, self.min_confidence, self.timeout_s = usd_per_call, min_confidence, timeout_s
        self._resolver, self._post = resolver, poster or _urllib_post
        self._key: str | None = None

    def __repr__(self) -> str:
        return f"JevHttpProvider(model={self.model!r}, consent={self.consent}, key=***)"

    def payload(self, request: DecisionRequest) -> dict[str, Any]:
        return {"model": self.model, "state": request.state(),
                "questions": {request.question_id: {"type": "choice", "instructions": request.instructions,
                                                    "criteria": dict(request.options)}}}

    def decide(self, request: DecisionRequest) -> DecisionResult:
        started = time.perf_counter()
        if not self.consent:
            return failed(self.name, "no consent to send situations to the hosted model", started, self.model)
        try:
            if self._key is None:
                self._key = resolve_secret(self.secret_ref, self._resolver)
            body = json.dumps(self.payload(request)).encode("utf-8")
            status, raw = self._post(f"{self.base_url}/systemone", body,
                                     {"Authorization": f"Bearer {self._key}", "Content-Type": "application/json"},
                                     self.timeout_s)
        except DecisionModelError as exc:
            return failed(self.name, str(exc), started, self.model)
        except Exception as exc:      # transport errors may echo the request: keep only the type
            return failed(self.name, f"request failed ({type(exc).__name__})", started, self.model)
        if status != 200:
            return failed(self.name, f"HTTP {status}", started, self.model)
        try:
            data = json.loads(raw)
            answer = data["answers"][request.question_id]
        except (ValueError, KeyError, TypeError):
            return failed(self.name, "invalid response", started, self.model)
        returned = data.get("model") if isinstance(data, dict) else None
        if self.model not in ("jev-latest", "jev-preview") and returned != self.model:
            return failed(self.name, "model version mismatch", started, self.model)
        if not isinstance(answer, Mapping):
            return failed(self.name, "invalid response", started, self.model)
        return finish(self.name, request, answer.get("choice"), answer.get("probabilities"), answer.get("confidence"),
                      started, usd=jev_usd(data, self.usd_per_call), model=str(returned or self.model), min_confidence=self.min_confidence)


class CogitPluginProvider:
    """A ``cogit.plugins`` decision package: its object's ``decide(request)`` or ``predict(request)``, duck-typed.

    A plugin shaped like cogit-decisions' ``DecisionsPlugin.decide(situation, options, instructions=..., ...)`` is called
    with those separate arguments (only the keywords its signature accepts); any other callable, such as a legacy
    custom ``decide(wire)``, gets one plain dict (``state``, ``questions``). It may answer with a mapping or an object carrying
    ``choice``, ``probabilities`` and ``confidence`` (top level or under ``answers[question_id]``)."""

    def __init__(self, plugin: Any, *, name: str = "cogit", usd_per_call: float | None = None,
                 min_confidence: float = DEFAULT_MIN_CONFIDENCE) -> None:
        call = getattr(plugin, "decide", None) or getattr(plugin, "predict", None)
        if not callable(call):
            raise DecisionModelError("the cogit plugin has neither decide() nor predict()")
        self._call, self.name = call, name
        self._lock = threading.Lock()       # guards the one-time configuration; decide() itself shares no mutable state
        self.usd_per_call, self.min_confidence = usd_per_call, min_confidence
        self.model = str(getattr(plugin, "model", "") or getattr(plugin, "name", "") or name)

    def _invoke(self, request: DecisionRequest) -> Any:
        try:
            params: Mapping[str, inspect.Parameter] = inspect.signature(self._call).parameters
        except (TypeError, ValueError):
            params = {}
        if "situation" in params or "options" in params:
            extra = {"instructions": request.instructions, "question_id": request.question_id}
            takes_any = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
            kw = {k: v for k, v in extra.items() if takes_any or k in params}
            return self._call(request.state(), dict(request.options), **kw)
        return self._call({"state": request.state(), "questions": {request.question_id: {
            "type": "choice", "instructions": request.instructions, "criteria": dict(request.options)}}})

    def decide(self, request: DecisionRequest) -> DecisionResult:
        started = time.perf_counter()
        try:
            raw = self._invoke(request)
        except Exception as exc:
            return failed(self.name, f"plugin failed ({type(exc).__name__})", started, self.model)

        def get(obj: Any, key: str) -> Any:
            return obj.get(key) if isinstance(obj, Mapping) else getattr(obj, key, None)

        def pick(obj: Any) -> Any:
            """``choice``, else the cogit-decisions DecisionResult's ``selected_option`` (a non-empty string either way)."""
            for key in ("choice", "selected_option"):
                val = get(obj, key)
                if isinstance(val, str) and val:
                    return val
            return None

        answers = get(raw, "answers")
        ans = get(answers, request.question_id) if answers is not None else raw
        choice = pick(ans) or (pick(raw) if ans is not raw else None)
        return finish(self.name, request, choice, get(ans, "probabilities"), get(ans, "confidence"), started,
                      usd=self.usd_per_call, model=self.model, min_confidence=self.min_confidence)


def discover_cogit(names: tuple[str, ...] = COGIT_NAMES, group: str = COGIT_GROUP) -> Any | None:
    """The first installed ``cogit.plugins`` entry point with one of these names, loaded and instantiated (None: none)."""
    try:
        eps = importlib.metadata.entry_points(group=group)
    except Exception:
        return None
    for ep in eps:
        if ep.name in names:
            try:
                obj = ep.load()
                return obj() if isinstance(obj, type) or (callable(obj) and not hasattr(obj, "decide")
                                                         and not hasattr(obj, "predict")) else obj
            except Exception:
                return None
    return None


def configure_cogit(plugin: Any, cfg: Mapping[str, Any], environ: Mapping[str, str] | None = None) -> bool:
    """Configure a cogit-decisions plugin from a ``TYPESAFE_API_KEY`` in the environment: true when it was configured.

    Only the secret reference (``env://TYPESAFE_API_KEY``) is handed over, never the key's value. A plugin without
    ``configure`` or a failing one stays as it is (its own decide() then fails closed)."""
    env = os.environ if environ is None else environ
    configure = getattr(plugin, "configure", None)
    if not callable(configure) or not str(env.get("TYPESAFE_API_KEY", "")).strip():
        return False
    settings = {"secret_ref": str(cfg.get("secret_ref") or DEFAULT_SECRET_REF), "model": str(cfg.get("model") or JEV_MODEL),
                "base_url": str(cfg.get("base_url") or JEV_BASE_URL), "consent": consent_given(cfg, env)}
    try:
        configure(settings)
    except Exception:
        return False
    return True


def settings_of(settings: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The ``decision_model`` block of board-settings.json (read fresh), or {}."""
    if settings is None:
        from . import config
        settings = config.settings()
    block = settings.get(SETTINGS_KEY) if isinstance(settings, Mapping) else None
    return dict(block) if isinstance(block, Mapping) else {}


def _num(v: Any, default: float | None) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else default


def build_provider(backend: str, cfg: Mapping[str, Any] | None = None, *, environ: Mapping[str, str] | None = None,
                   resolver: Any = None, poster: Poster | None = None, plugin: Any = None,
                   configure: bool = False) -> DecisionModelProvider:
    """One provider by name, configured from a ``decision_model`` block. Raises DecisionModelError for an unknown one."""
    cfg = dict(cfg or {})
    min_conf = _num(cfg.get("min_confidence"), DEFAULT_MIN_CONFIDENCE) or DEFAULT_MIN_CONFIDENCE
    price = _num(cfg.get("usd_per_call"), None)
    if backend == "jev":
        return JevHttpProvider(secret_ref=str(cfg.get("secret_ref") or DEFAULT_SECRET_REF),
                               consent=consent_given(cfg, environ), model=str(cfg.get("model") or JEV_MODEL),
                               base_url=str(cfg.get("base_url") or JEV_BASE_URL), usd_per_call=price,
                               min_confidence=min_conf, timeout_s=_num(cfg.get("timeout_s"), DEFAULT_TIMEOUT_S) or DEFAULT_TIMEOUT_S,
                               resolver=resolver, poster=poster)
    if backend == "cogit":
        found = plugin if plugin is not None else discover_cogit()
        if found is None:
            raise DecisionModelError("no cogit.plugins decision package is installed")
        if configure:
            configure_cogit(found, cfg, environ)
        return CogitPluginProvider(found, usd_per_call=price, min_confidence=min_conf)
    raise DecisionModelError(f"unknown decision model backend: {backend!r}")


def configured_provider(settings: Mapping[str, Any] | None = None, **kw: Any) -> DecisionModelProvider | None:
    """The opt-in provider from the settings, or None: the decision engine alone (the safe default). Never raises."""
    cfg = settings_of(settings)
    if cfg.get("enabled") is not True:
        return None
    try:
        return build_provider(str(cfg.get("backend") or "jev"), cfg, **kw)
    except (DecisionModelError, ValueError):
        return None


# --- the pre-dispatch scope gate (POST /api/threads/new): is this brief one deliverable, or several bundled? ---------------
SCOPE_OPTIONS: dict[str, str] = {
    "single": "the brief asks for one focused deliverable (one change, one pull request) that one agent can finish",
    "split": "the brief bundles several distinct deliverables or pull requests, or is far too large for one thread",
}
SCOPE_INSTRUCTIONS = ("A new coding thread is about to be dispatched with the brief below. Is it one focused deliverable "
                      "(choose single), or does it bundle several distinct deliverables or pull requests, or is it "
                      "oversized for one thread (choose split)?")
SCOPE_MIN_CHARS = 400          # a shorter brief is never challenged: the gate costs nothing for the common small thread
SCOPE_TIMEOUT_S = 5.0          # the gate is fast or it is skipped: dispatch never waits on a slow model
SCOPE_MAX_SPLITS = 6
SCOPE_PROMPT = ("Do you really want to dispatch this as one thread? Rewrite/split it or resubmit with "
                "`confirm_bundled=true`.")
_ITEM = re.compile(r"^\s*(?:\d{1,2}[.)]|[-*\u2022]|\(?[a-z][.)])\s+(\S.*)$", re.IGNORECASE)
_scope_log = logging.getLogger(__name__ + ".scope")
_scope_lock = threading.Lock()
SCOPE_PROVIDER_TTL_S = 60.0     # a provider (and its resolved key) is reused this long, so a rotated key is picked up
_scope_provider: tuple[str, Any, float] | None = None     # (settings fingerprint, provider, built at)


def proposed_splits(text: str) -> list[str]:
    """The brief's own top-level list items (numbered or bulleted lines), each cut to 120 characters, as the suggested
    separate threads; empty when the brief has no list. Pure."""
    items = [m.group(1).strip()[:120] for line in text.splitlines() if (m := _ITEM.match(line))]
    return items[:SCOPE_MAX_SPLITS] if len(items) >= 2 else []


def challenge_id(title: str, text: str) -> str:
    """A stable short id of one brief (the same brief always gets the same id)."""
    return hashlib.sha256(f"{title.strip()}\n{text.strip()}".encode()).hexdigest()[:12]


def _scope_provider_for(settings: Mapping[str, Any] | None) -> Any | None:
    """The configured provider with its timeout capped for the gate; built once per settings value, under a lock."""
    global _scope_provider
    cfg = settings_of(settings)
    if cfg.get("enabled") is not True:
        return None
    cfg["timeout_s"] = min(_num(cfg.get("timeout_s"), SCOPE_TIMEOUT_S) or SCOPE_TIMEOUT_S, SCOPE_TIMEOUT_S)
    fingerprint = json.dumps([cfg, consent_given(cfg)], sort_keys=True, default=str)
    now = time.monotonic()
    with _scope_lock:
        if _scope_provider is not None and _scope_provider[0] == fingerprint and now - _scope_provider[2] < SCOPE_PROVIDER_TTL_S:
            return _scope_provider[1]
    provider = configured_provider({SETTINGS_KEY: cfg})
    with _scope_lock:
        _scope_provider = (fingerprint, provider, now) if provider is not None else None
    return provider


def scope_check(title: str, text: str, settings: Mapping[str, Any] | None = None,
                provider: DecisionModelProvider | None = None) -> dict[str, Any] | None:
    """Ask the decision model whether a brief bundles several deliverables. None: let it through (a small brief, no model
    configured, or the model failed or was unsure: fail open with a warning, so dispatch never waits on it). Otherwise
    the challenge: ``{needs_confirmation, challenge_id, reason, proposed_splits, prompt}``. Never raises; holds no lock
    of the board's while it waits on the network."""
    try:
        if len(text.strip()) < SCOPE_MIN_CHARS:
            return None
        chosen = provider or _scope_provider_for(settings)
        if chosen is None:
            return None
        request = DecisionRequest({"title": title.strip()[:200], "brief": text}, SCOPE_OPTIONS, SCOPE_INSTRUCTIONS,
                                  question_id="brief_scope")
        result = chosen.decide(request)
        if result.error or not result.choice:
            _scope_log.warning("scope gate skipped: decision model unavailable (%s)", result.error or "no answer")
            return None
        if result.choice != "split" or result.escalate:      # single, or a low-confidence split: dispatch goes on
            return None
        splits = proposed_splits(text)
        conf = f" (confidence {result.confidence:.2f})" if result.confidence is not None else ""
        return {"needs_confirmation": True, "challenge_id": challenge_id(title, text),
                "reason": f"The decision model judges this brief to bundle several deliverables or to be too large for one "
                          f"thread{conf}.",
                "proposed_splits": splits, "prompt": SCOPE_PROMPT}
    except Exception as exc:        # never let the gate break a dispatch
        _scope_log.warning("scope gate skipped: %s", type(exc).__name__)
        return None
