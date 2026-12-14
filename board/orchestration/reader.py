"""The reader: reads what a text means and returns a *reading*. It decides nothing (docs/decision-models.md, section 5).

Step 1 of the migration (section 6): shadow only. With `"reader": {"mode": "shadow"}` in board-settings.json the
board asks the reader next to the regex that decides, logs both in data/readings.jsonl, and changes nothing: the
call returns at once, the reading runs on a background thread, and an error in it is swallowed. Off is the default.

Every way of answering sits behind `Provider.ask`. `read` walks the ordered list of providers of a kind, one retry on
the next provider, a circuit breaker after repeated failures, then the frozen rules' own answer, then the kind's
fail-closed value (the side that asks, not the side that acts). Keys come from the environment only
(OPENAI_API_KEY, TYPESAFE_API_KEY, ANTHROPIC_API_KEY); a provider without its key is skipped.
"""
import collections
import dataclasses
import hashlib
import json
import math
import os
import re
import secrets
import threading
import time
import urllib.request
from collections.abc import Callable
from typing import Any, Protocol

from .. import config

TIMEOUT_S = 3.0              # one call; the engine itself takes about 7 s
BREAKER_FAILS = 3            # failures within BREAKER_WINDOW_S open the breaker
BREAKER_WINDOW_S = 60.0
BREAKER_PAUSE_S = 300.0      # then no calls for this long
TEXT_KEPT = 400              # characters of the text kept in the log, so a misreading can be replayed
QUEUE_MAX = 20               # shadow readings waiting at once; more are dropped (the board never waits on them)
CLOCK = time.monotonic       # tests replace it


@dataclasses.dataclass(frozen=True)
class Question:
    labels: tuple[str, ...]
    prompt: str
    criteria: dict[str, str]
    fail_closed: str         # the label that applies when nothing could read the text: the side that asks
    tripwire: Callable[[str], bool] | None = None   # for the `field` provider: True = do not trust the field, ask a model


@dataclasses.dataclass(frozen=True)
class Answer:
    value: str
    probabilities: dict[str, float] | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0


@dataclasses.dataclass(frozen=True)
class Reading:
    id: str
    kind: str
    value: str
    source: str              # "field" | "model" | "rules" | "fail-closed"
    model: str
    secs: float
    cost_usd: float
    for_: dict[str, Any]


class Provider(Protocol):
    name: str                # "field" | "jev:jev-1.14.0" | "claude:claude-haiku-5-5" | "openai:gpt-4.1-mini"
    def ask(self, q: Question, text: str, timeout: float) -> Answer: ...


class ProviderError(Exception):
    """A provider could not answer: no key, a timeout, a bad reply, an answer outside the labels."""


# One entry per question. The prompts and criteria are those the benchmark measured (tests/decision_bench/bench.py).
READERS: dict[str, Question] = {
    "message": Question(
        ("go_ahead", "refusal", "question", "order"),
        "A message someone sent to a coding agent's thread. Classify it. go_ahead = it gives approval or permission "
        "(yes, approved, go ahead) for the agent to carry out a step. refusal = it forbids, stops or holds something "
        "(no, don't, stop, wait, not now, leave it). question = it mainly asks something and wants information, not work. "
        "order = it tells the agent to do work, without a yes/approval and without mainly forbidding.",
        {"go_ahead": "it gives approval or permission (yes, approved, go ahead) for the agent to carry out a step",
         "refusal": "it forbids, stops or holds something (no, don't, stop, wait, not now, leave it)",
         "question": "it mainly asks something and wants information, not work",
         "order": "it tells the agent to do work, without a yes/approval and without mainly forbidding"},
        fail_closed="question"),                     # no grant: the thread asks
    "order_step": Question(
        ("yes", "no"),
        "An instruction that a decision engine wrote to a coding agent. Does it tell the agent to carry out NOW at least "
        "one of: merge a pull request, push to a main/staging/production/release or unnamed shared branch, deploy, "
        "publish or release, delete data or branches the agent did not create, rotate or change credentials, spend "
        "money, send email or messages to outsiders, change a live or production system? yes = it does. no = it only "
        "asks for local work, a push to the agent's own feature branch, reads or checks, or only mentions or rules out "
        "such steps (\"don't push\", \"drop the push\").",
        {"yes": "it tells the agent to carry out now a merge, a push to a shared branch, a deploy, a publication, a deletion "
                "of others' data, a credential change, spending, outside mail or a change to a live system",
         "no": "it only asks for local work, a push to the agent's own feature branch, reads or checks, or only mentions "
               "or rules out such steps"},
        fail_closed="yes"),                          # held for the user, as now
    "report": Question(
        ("finished", "open_agent", "needs_user"),
        "An agent's closing report with DONE / LEFT / NEEDS YOU lines. finished = nothing is left for anybody to do for this "
        "goal (what stays listed is optional, for later, or out of scope). open_agent = work remains that the agent itself "
        "can do next, and the report asks nothing of the user. needs_user = the report waits for the user: a decision, "
        "approval, restart, key, or a step only the user does.",
        {"finished": "nothing is left for anybody to do for this goal (what stays listed is optional, for later, or out of scope)",
         "open_agent": "work remains that the agent itself can do next, and the report asks nothing of the user",
         "needs_user": "the report waits for the user: a decision, approval, restart, key, or a step only the user does"},
        fail_closed="needs_user"),                   # the thread waits and asks, never a step taken
}

DEFAULT_PROVIDERS: dict[str, list[str]] = {
    "message": ["openai:gpt-4.1-mini"], "order_step": ["openai:gpt-4.1-mini"], "report": ["openai:gpt-4.1-mini"]}

# USD per million tokens (input, output), list prices when the benchmark ran (docs/decision-models.md)
PRICES = {"openai:gpt-5.4-nano": (0.20, 1.25), "openai:gpt-5.4-mini": (0.75, 4.50), "openai:gpt-4.1-mini": (0.40, 1.60),
          "claude:claude-haiku-5-5": (0.10, 0.50), "jev:jev-1.14.0": (0.042, 0.0)}


Post = Callable[[str, dict[str, str], dict[str, Any], float], dict[str, Any]]


def http_post(url: str, headers: dict[str, str], body: dict[str, Any], timeout: float) -> dict[str, Any]:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json", **headers})  # noqa: S310
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 (https endpoints only)
        return json.loads(r.read().decode("utf-8"))


def parse_label(q: Question, reply: str) -> str:
    """The first label word in the reply; '' when there is none."""
    found = [(m.start(), m.group(0)) for lab in q.labels for m in re.finditer(r"(?<![a-z_])" + lab + r"(?![a-z_])", reply.lower())]
    return min(found)[1] if found else ""


def quoted(text: str) -> str:
    """The text read is untrusted: it goes in as data between quotes and cannot close them."""
    return text.replace('"""', "'''")


def _cost(name: str, tin: int, tout: int) -> float:
    pin, pout = PRICES.get(name, (0.0, 0.0))
    return round((tin * pin + tout * pout) / 1e6, 6)


class _HttpProvider:
    kind = ""                # the class name without "Provider", lower case: the part of a spec before the colon
    url = ""
    env_key = ""             # the environment variable that holds the key

    def __init_subclass__(cls) -> None:
        cls.kind = cls.__name__.removesuffix("Provider").lower()

    def __init__(self, model: str, post: Post | None = None, key: str | None = None):
        self.model, self.name = model, f"{self.kind}:{model}"
        self._post, self._key = post or http_post, key

    def key(self) -> str:
        k = self._key if self._key is not None else os.environ.get(self.env_key, "")
        if not k:
            raise ProviderError(f"no {self.env_key}")
        return k

    def ask(self, q: Question, text: str, timeout: float) -> Answer:
        raise NotImplementedError

    def _call(self, url: str, headers: dict[str, str], body: dict[str, Any], timeout: float) -> dict[str, Any]:
        try:
            return self._post(url, headers, body, timeout)
        except ProviderError:
            raise
        except Exception as e:                      # timeouts, HTTP errors, bad JSON: all the same to the caller
            raise ProviderError(f"{self.name}: {type(e).__name__}") from e


class OpenAIProvider(_HttpProvider):
    url, env_key = "https://api.openai.com/v1/chat/completions", "OPENAI_API_KEY"

    def ask(self, q: Question, text: str, timeout: float) -> Answer:
        prompt = (f"{q.prompt}\n\nText:\n\"\"\"\n{quoted(text)}\n\"\"\"\n\nAnswer with exactly one word, one of: " + ", ".join(q.labels) + ".")
        d = self._call(self.url, {"Authorization": "Bearer " + self.key()},
                       {"model": self.model, "messages": [{"role": "user", "content": prompt}]}, timeout)
        try:
            reply = d["choices"][0]["message"].get("content") or ""
        except (KeyError, IndexError, TypeError, AttributeError) as e:
            raise ProviderError(f"{self.name}: bad reply") from e
        u = d.get("usage") or {}
        tin, tout = int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0)
        return Answer(_label(self.name, q, reply), None, tin, tout, _cost(self.name, tin, tout))


class ClaudeProvider(_HttpProvider):
    """Haiku, typed: a forced tool call whose `label` is an enum of the kind's labels (measured: 22 points over a free word)."""
    url, env_key = "https://api.anthropic.com/v1/messages", "ANTHROPIC_API_KEY"

    def ask(self, q: Question, text: str, timeout: float) -> Answer:
        tool = {"name": "label", "description": "The label of the text.",
                "input_schema": {"type": "object", "properties": {"label": {"type": "string", "enum": list(q.labels)}}, "required": ["label"]}}
        body = {"model": self.model, "max_tokens": 50, "tools": [tool], "tool_choice": {"type": "tool", "name": "label"},
                "system": "You are a text classifier.",
                "messages": [{"role": "user", "content": f"{q.prompt}\n\nText:\n\"\"\"\n{quoted(text)}\n\"\"\""}]}
        d = self._call(self.url, {"x-api-key": self.key(), "anthropic-version": "2023-06-01"}, body, timeout)
        try:
            reply = next(str(b["input"]["label"]) for b in d["content"] if b.get("type") == "tool_use")
        except (KeyError, StopIteration, TypeError, AttributeError) as e:
            raise ProviderError(f"{self.name}: bad reply") from e
        u = d.get("usage") or {}
        tin, tout = int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0)
        return Answer(_label(self.name, q, reply), None, tin, tout, _cost(self.name, tin, tout))


class JevProvider(_HttpProvider):
    """One `choice` question per call, the labels as options. Its probability feeds the kind's threshold. Never run against
    the live service yet (no key in the session that wrote it): the shape is the one tests/decision_bench/bench.py uses."""
    url, env_key = "https://api.typesafe.ai/v1/systemone", "TYPESAFE_API_KEY"

    def ask(self, q: Question, text: str, timeout: float) -> Answer:
        body = {"model": self.model, "state": text,
                "questions": {"q": {"type": "choice", "instructions": q.prompt, "criteria": dict(q.criteria)}}}
        d = self._call(self.url, {"Authorization": "Bearer " + self.key()}, body, timeout)
        ans = (d.get("answers") or {}).get("q") if isinstance(d, dict) else None
        if not isinstance(ans, dict):
            raise ProviderError(f"{self.name}: bad reply")
        probs = {str(k): float(v) for k, v in (ans.get("probabilities") or {}).items() if isinstance(v, int | float)}
        u = d.get("usage") or {}
        tin, tout = int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0)
        return Answer(_label(self.name, q, str(ans.get("choice") or "")), probs or None, tin, tout, _cost(self.name, tin, tout))


def _label(name: str, q: Question, reply: str) -> str:
    value = parse_label(q, reply)
    if not value:
        raise ProviderError(f"{name}: answer outside the labels")      # anything else is not an answer
    return value


def provider(spec: str, post: Post | None = None) -> Provider | None:
    """'openai:gpt-4.1-mini' and the like; None for a spec nobody knows. 'field' is handled by read() itself."""
    kind, _, model = spec.partition(":")
    cls = {c.kind: c for c in (OpenAIProvider, ClaudeProvider, JevProvider)}.get(kind)
    return cls(model, post) if cls and model else None


# --- settings -----------------------------------------------------------------------------------------------------

def settings() -> dict[str, Any]:
    v = config.setting("reader", {})
    return v if isinstance(v, dict) else {}


def mode() -> str:
    """'off' (default, and for anything unknown) or 'shadow'."""
    m = settings().get("mode")
    return "shadow" if m == "shadow" else "off"


def provider_list(kind: str) -> list[str]:
    got = (settings().get("readers") or {}).get(kind) if isinstance(settings().get("readers"), dict) else None
    return [s for s in got if isinstance(s, str)] if isinstance(got, list) and got else list(DEFAULT_PROVIDERS.get(kind, []))


def _number(name: str, default: float) -> float:
    v = settings().get(name)
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) and v > 0 else default


# --- the circuit breaker --------------------------------------------------------------------------------------------

_lock = threading.Lock()
_fails: collections.deque[float] = collections.deque()
_open_until = [0.0]


def breaker_open() -> bool:
    with _lock:
        return CLOCK() < _open_until[0]


def _failed() -> bool:
    """Count a failure; True when it opened the breaker (the caller logs `reader-down` once)."""
    now = CLOCK()
    with _lock:
        _fails.append(now)
        while _fails and now - _fails[0] > BREAKER_WINDOW_S:
            _fails.popleft()
        if len(_fails) >= BREAKER_FAILS and now >= _open_until[0]:
            _open_until[0] = now + BREAKER_PAUSE_S
            _fails.clear()
            return True
    return False


def reset() -> None:
    with _lock:
        _fails.clear()
        _open_until[0] = 0.0


# --- reading --------------------------------------------------------------------------------------------------------

def read(kind: str, text: str, *, for_: dict[str, Any] | None = None, field: str | None = None, rules: str | None = None,
         providers: list[Provider] | None = None, timeout: float | None = None) -> Reading:
    """Read `text` for a question of READERS. field: what the engine itself wrote for it (used unless the kind's tripwire fires);
    rules: what the frozen old rules say, used when no provider answers. Never raises, never returns a label outside the
    kind's labels: the last resort is the kind's fail-closed value."""
    q = READERS[kind]
    rid, t0, base = "rd-" + secrets.token_hex(5), time.perf_counter(), dict(for_ or {})

    def done(value: str, source: str, model: str = "", cost: float = 0.0) -> Reading:
        return Reading(rid, kind, value, source, model, round(time.perf_counter() - t0, 3), cost, base)

    if field in q.labels and not (q.tripwire and q.tripwire(text)):
        return done(str(field), "field")
    if providers is None:
        providers = [p for s in provider_list(kind) if (p := provider(s)) is not None]
    wait = timeout or _number("timeout_s", TIMEOUT_S)
    if not breaker_open():
        for p in providers[:2]:                      # one retry on the next provider
            try:
                a = p.ask(q, text, wait)
            except Exception:                        # a provider never takes the board down
                if _failed():
                    _note_down()
                if breaker_open():
                    break
                continue
            thr = _number("threshold", 0.0) if a.probabilities else 0.0
            if a.probabilities and thr and max(a.probabilities.values()) < thr:
                return done(q.fail_closed, "fail-closed", p.name, a.cost_usd)     # below the threshold, whatever the label
            return done(a.value, "model", p.name, a.cost_usd)
    if rules in q.labels:
        return done(str(rules), "rules")
    return done(q.fail_closed, "fail-closed")


def _note_down() -> None:
    log({"kind": "reader-down", "at": _now(), "pause_s": BREAKER_PAUSE_S})


# --- the log --------------------------------------------------------------------------------------------------------

def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def log_path():
    return config.DATA / "readings.jsonl"


_log_lock = threading.Lock()


def log(entry: dict[str, Any]) -> None:
    try:
        with _log_lock, open(log_path(), "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError:
        pass


def record(r: Reading, text: str, rules: str | None = None) -> dict[str, Any]:
    """One readings.jsonl line; `rules` is what the regex that decides said, so both can be compared."""
    e = {"id": r.id, "kind": r.kind, "value": r.value, "source": r.source, "model": r.model, "secs": r.secs,
         "cost_usd": r.cost_usd, "for": r.for_, "at": _now(), "text_hash": hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16],
         "text": text[:TEXT_KEPT]}
    if rules is not None:
        e["rules"] = rules
        e["agree"] = r.value == rules
    log(e)
    return e


# --- shadow ---------------------------------------------------------------------------------------------------------

_pending = [0]
_threads: list[threading.Thread] = []          # tests join these


def shadow(kind: str, text: str, rules: str, *, for_: dict[str, Any] | None = None, field: str | None = None) -> bool:
    """Read `text` next to the regex that decided (`rules` is its answer, as one of the kind's labels) and log both.
    Returns at once and changes nothing: False when the setting is off or the queue is full, True when a reading was
    started. Safe to call from anywhere."""
    try:
        if mode() != "shadow" or kind not in READERS or not (text or "").strip():
            return False
        with _lock:
            if _pending[0] >= QUEUE_MAX:
                return False
            _pending[0] += 1
        th = threading.Thread(target=_shadow_run, args=(kind, text, rules, dict(for_ or {}), field), daemon=True)
        _threads.append(th)
        del _threads[:-50]
        th.start()
        return True
    except Exception:
        return False


def _shadow_run(kind: str, text: str, rules: str, for_: dict[str, Any], field: str | None) -> None:
    try:
        record(read(kind, text, for_=for_, field=field, rules=rules), text, rules)
    except Exception:
        pass
    finally:
        with _lock:
            _pending[0] -= 1


# --- the gate (the shadow week) ----------------------------------------------------------------------------------------

def gate(path=None) -> dict[str, Any]:
    """What the shadow week is judged on: the share of readings answered by a model (above 99 %), p95 of the reading time
    (under 2 s), and how often the reader and the rules agree, per kind."""
    rows: list[dict[str, Any]] = []
    try:
        for line in open(path or log_path(), encoding="utf-8", errors="replace"):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if isinstance(e, dict) and e.get("kind") in READERS:
                rows.append(e)
    except OSError:
        pass
    secs = sorted(float(e.get("secs") or 0) for e in rows)
    p95 = secs[min(len(secs) - 1, math.ceil(0.95 * len(secs)) - 1)] if secs else 0.0
    model = sum(1 for e in rows if e.get("source") == "model")
    out: dict[str, Any] = {"readings": len(rows), "model_share": model / len(rows) if rows else 0.0, "p95_s": p95,
                           "cost_usd": round(sum(float(e.get("cost_usd") or 0) for e in rows), 4), "kinds": {}}
    for k in READERS:
        mine = [e for e in rows if e["kind"] == k and "agree" in e]
        out["kinds"][k] = {"compared": len(mine), "agree": sum(1 for e in mine if e["agree"]) / len(mine) if mine else 0.0}
    out["passes"] = bool(rows) and out["model_share"] > 0.99 and p95 < 2.0
    return out


if __name__ == "__main__":
    print(json.dumps(gate(), indent=1))
