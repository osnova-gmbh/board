"""Pure stream, log, session, and command-line usage parsing for agent engines.

Imports only Python stdlib and sibling pure modules in board/engines/ (caps, events, pricing); never imports Board
persistence, threads, limits, continuity, cloud, or store state. Board-specific ledger I/O, backfill, and dashboard
aggregation stay in board/usage.py, which re-exports these names for compatibility."""
from __future__ import annotations

import json
import os
import pathlib
import re
import time
from collections.abc import Callable
from typing import Any

from . import events, pricing
from .caps import AGY, ANTIGRAVITY, CAPS, CLAUDE, CODEX, FIXTURE, PI, caps_of

# What a run's own command line asks for: the engine, the model and the effort. Every agent started has them recorded
# from the arguments it really got, never from thread settings; the engine's own report (Claude's first line, Codex's
# session file, Pi's state) is added when it comes.
UNSET = ("", "default", "(default)", "unknown", "(unknown)")
# Legacy cloud configurations did not set effort. Preserve that fact on historical runs. The one value missing()
# accepts that names no effort, so a cloud run says so plainly instead of leaving it open.
CLOUD_EFFORT = "unknown (cloud)"
AGY_MODEL_EFFORT = re.compile(r"-(?:none|low|medium|high|xhigh|max)$")

PRICES = pricing.CLAUDE_PRICES
FALLBACK_PRICES = pricing.FALLBACK_PRICES
usage_usd = pricing.usage_usd
_usd_by_model = pricing.usd_by_model
price_source = pricing.price_source
known_price = pricing.known_price
_n = pricing.count


def facts_of(argv: list[Any], cfg: dict[str, Any] | None = None, *, claude_exe: str = "") -> dict[str, str]:
    """{engine, model, effort} from an agent's command line. cfg: a runner's run.json (steer_runner.py, codex_runner.py),
    which holds the agent's own command line (argv) or, for codex_runner.py, its model and effort. A value the command
    line doesn't set is '' (missing() names it). claude_exe: optional host-configured Claude binary path."""
    def flag(a: list[str], *names: str) -> str:
        for n in names:
            if n in a[:-1]:
                return str(a[a.index(n) + 1])
        return ""
    cfg = cfg or {}
    engine = str(cfg.get("engine") or (CODEX if cfg.get(CODEX) else ""))
    if engine == CODEX:                            # codex_runner.py: turn/start takes its model and effort
        return {"engine": CODEX, "model": str(cfg.get("model") or ""), "effort": str(cfg.get("effort") or ""),
                "serviceTier": str(cfg.get("tier") or "normal")}
    a = [str(x) for x in (cfg.get("argv") or argv or [])]
    exe = pathlib.PurePath(a[0]).name.lower() if a else ""
    if engine == FIXTURE or (not engine and any("fixture_agent" in x for x in a)):
        return {"engine": FIXTURE, "model": flag(a, "--model") or "fixture-mixed", "effort": flag(a, "--effort") or "high"}
    if engine == PI or (not engine and "--thinking" in a):
        return {"engine": PI, "model": flag(a, "--model"), "effort": flag(a, "--thinking")}
    if engine == ANTIGRAVITY or (not engine and exe.startswith(AGY)):
        model = flag(a, "--model")
        suffix = AGY_MODEL_EFFORT.search(model)   # a slug that ends in its effort ("...-low") takes no --effort
        return {"engine": ANTIGRAVITY, "model": model, "effort": flag(a, "--effort") or (suffix.group(0)[1:] if suffix else "")}
    if engine == CLAUDE or exe.startswith(CLAUDE) or (bool(claude_exe) and bool(a) and a[0] == claude_exe):
        return {"engine": CLAUDE, "model": flag(a, "--model"), "effort": flag(a, "--effort")}
    if exe.startswith(CODEX) or a[1:2] == ["exec"]:
        effort = next((x.split("=", 1)[1] for x in a if x.startswith("model_reasoning_effort=")), "")
        tier = next((x.split("=", 1)[1] for x in a if x.startswith("service_tier=")), "normal")
        return {"engine": CODEX, "model": flag(a, "-m", "--model"), "effort": effort, "serviceTier": tier}
    return {"engine": "", "model": "", "effort": ""}            # no agent the board knows: nothing to record


def missing(row: dict[str, Any]) -> list[str]:
    """Which of model and effort a run's record leaves open ('', "default", "codex (default)", ...): a run must say
    both."""
    out = []
    for k in ("model", "effort"):
        v = str(row.get(k) or "").strip().lower()
        if k == "effort" and v == CLOUD_EFFORT:
            continue                                 # a platform limit, said as such (CLOUD_EFFORT)
        if v in UNSET or v.endswith("default)"):
            out.append(k)
    return out


def header(facts: dict[str, Any], **extra: Any) -> dict[str, Any]:
    """The first line of a run's log: the engine, model and effort its command line asks for ({} for a program that
    is no agent)."""
    if not facts.get("engine"):
        return {}
    row = {"type": "board.run", "engine": facts.get("engine") or "", "model": facts.get("model") or "",
           "effort": facts.get("effort") or "", "from": "command line", **extra}
    if facts.get("serviceTier") in pricing.TIERS:
        row["serviceTier"] = facts["serviceTier"]
    gone = missing(row)
    if gone:
        row["missing"] = gone
    return row


def agy_reported(sid: str, find: Callable[[str], str] | None = None) -> dict[str, str]:
    """The model agy says its turns ran on: the last "model" of its conversation's transcript
    (~/.gemini/antigravity-cli/brain/<id>/..., located by find). agy's model names end in their
    effort ("gemini-4-hydrogen-high"): that ending is the effort it ran with. {} when no turn ran (a quota error)."""
    if find is None:
        return {}
    path = find(sid)
    model = ""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"model"' not in line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if isinstance(ev, dict) and ev.get("model"):
                    model = str(ev["model"])
    except (OSError, TypeError):
        return {}
    if not model:
        return {}
    m = AGY_MODEL_EFFORT.search(model)
    return {"model": model, **({"effort": m.group(0)[1:]} if m else {})}


def codex_reported(sid: str, find: Callable[[str], str] | None = None) -> dict[str, str]:
    """The model and effort Codex says it ran with: the last turn_context of its session file (~/.codex/sessions,
    located by find)."""
    if find is None:
        return {}
    path = find(sid)
    got: dict[str, str] = {}
    if not path:
        return got
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"turn_context"' not in line:
                    continue
                try:
                    p = (json.loads(line).get("payload") or {})
                except ValueError:
                    continue
                if isinstance(p, dict) and (p.get("model") or p.get("effort")):
                    got = {k: str(p[k]) for k in ("model", "effort") if p.get(k)}
    except OSError:
        return {}
    return got


def _use_row(model: str, n_in: int, n_cw: int, n_out: int, n_cr: int, usd: float | None) -> dict[str, Any]:
    return {"model": model, "in": _n(n_in), "cw": _n(n_cw), "out": _n(n_out), "cr": _n(n_cr), "usd": usd}


def _reasoning(u: dict[str, Any]) -> int:
    """Reasoning/thought tokens a usage dict reports, under the names Codex and Antigravity use. They are part of the
    output count (reported apart, never added to it again)."""
    for k in ("reasoning_output_tokens", "reasoningOutputTokens", "reasoning_tokens", "thoughtTokens", "thinking_tokens"):
        if isinstance(u.get(k), (int, float)) and not isinstance(u.get(k), bool):
            return _n(u[k])
    return 0


class TokenCount:
    """The tokens a run used, from its log lines, in two forms.

    "use": the run's own share by model: new input ("in"), cache writes ("cw"), output ("out"), cache reads ("cr") and
    the dollars at API list prices ("usd", None where nothing prices the model). It is never a running total unless
    cum=True is explicitly set (local Antigravity and Codex session totals,
    which downstream aggregators difference by (engine, session or thread)):
    - Claude: the sum of every result line's model_usage_since_last_result, else modelUsage when fresh=True, else
      per-run result.usage attributed to the run's model. A log with none of those keeps the running total (cum=True);
    - Codex, Antigravity and Pi: the runners write a "board.usage" line for every model call (codex_runner.py: the
      app-server's thread/tokenUsage/updated; antigravity_cloud_runner.py: ACP prompt usage; steer_runner.py: Pi/agy),
      local agy and codex exec report session snapshots via turn.completed;
    - cloud: the result's board_usage (the turn's tokens by model, cloud_runner.py) or Antigravity Cloud result.usage.
    fresh: a single call that starts its own session (the decider, a summary, an unresumed run or review): its
    modelUsage is its own share.

    "tokens": new input + cache writes + output (cache reads are the same context read again); with "use" and cum=False
    it is the run's own share. With cum=True it is a session running total (differenced from the prior run of the same
    session/thread by resolve_own_runs).

    And what the run cost at API list prices (spend, by model): the sum of every result line's
    model_usage_since_last_result (or per-run result.usage); a log without those gets its LAST result's modelUsage,
    which is already the running total of the whole log."""

    def __init__(self, fresh: bool = False, resumed_codex: bool = False, session_id: str = "", *,
                 engine: str = "", where: str = "", model: str = "", service_tier: str = "", at: float = 0.0,
                 now: Callable[[], float] | None = None) -> None:
        self.fresh = fresh
        self.resumed_codex = resumed_codex
        self.codex_cum = False
        self.session_id = str(session_id or "")
        self.model_hint = model
        self.provider = engine
        self.where = where
        self.service_tier = service_tier
        self.at = at
        self._now = now
        self.cloud_zero = False
        self.usage_events: set[str] = set()
        self.price_sources: dict[str, set[str]] = {}
        self.seen_board_usage = False
        self.use_source = ""
        self.claude: int | None = None
        self.turns = 0
        self.since: dict[str, float] | None = None
        self.last_cum: dict[str, float] = {}
        self.agent_turns = 0
        self.last_context_tokens = 0
        self.use: dict[str, dict[str, Any]] = {}
        self.use_ok = True               # false once a Claude result has no own share to add (see the class doc)

    def add(self, model: str, n_in: int, n_cw: int, n_out: int, n_cr: int, usd: float | None, n_re: int = 0,
            *, single_call: bool = False) -> None:
        n_in, n_cw, n_out, n_cr, n_re = _n(n_in), _n(n_cw), _n(n_out), _n(n_cr), _n(n_re)   # untrusted log numbers
        if isinstance(usd, float) and not (usd == usd and 0 <= usd < float("inf")):
            usd = None                                  # NaN, inf or negative dollars are no price
        elif isinstance(usd, (int, float)) and usd < 0:
            usd = None
        r = self.use.setdefault(model, _use_row(model, 0, 0, 0, 0, None))
        codex = self.engine() == CODEX
        if codex:
            at_s = self.at or (self._now() if self._now is not None else time.time())
            usd, source = pricing.codex_price(model, self.service_tier, at_s,
                                              (n_in, n_cw, n_out, n_cr), single_call=single_call)
            self.price_sources.setdefault(model, set()).add(source)
        elif usd is None:                              # a CLI that reports tokens but no dollars: the API-equivalent estimate
            usd, _src = pricing.estimate_for(self.engine(), model, n_in, n_cw, n_out, n_cr)
        if n_re:
            r["re"] = r.get("re", 0) + n_re
        r["in"] += n_in
        r["cw"] += n_cw
        r["out"] += n_out
        r["cr"] += n_cr
        if usd is not None:
            total = (r["usd"] or 0.0) + float(usd)
            r["usd"] = total if codex else round(total, 6)

    def engine(self) -> str:
        """The subscription engine that reported tokens without API cost."""
        if self.provider in (CODEX, ANTIGRAVITY):
            return self.provider
        return CODEX if self.resumed_codex else ""

    def _add_claude(self, mu: dict[str, Any]) -> None:
        for m, v in mu.items():
            if isinstance(v, dict):
                self.add(str(m), v.get("inputTokens") or 0, v.get("cacheCreationInputTokens") or 0,
                         v.get("outputTokens") or 0, v.get("cacheReadInputTokens") or 0, usage_usd(m, v))

    def _add_result_usage(self, u: dict[str, Any], model: str, *, claude_semantics: bool) -> bool:
        raw_in = _n(u.get("input_tokens"))
        cached = _n(u.get("cache_read_input_tokens") or u.get("cache_read_tokens"))
        cw = _n(u.get("cache_creation_input_tokens") or u.get("cache_write_tokens"))
        out_tok = _n(u.get("output_tokens")) + _n(u.get("thought_tokens") or u.get("thinking_tokens"))
        if not any((raw_in, cached, cw, out_tok)):
            return False
        new_in = raw_in if (claude_semantics or cw > 0 or raw_in < cached) else max(0, raw_in - cached)
        usd = usage_usd(model, {"inputTokens": new_in, "cacheCreationInputTokens": cw,
                                "outputTokens": out_tok, "cacheReadInputTokens": cached}) if model else None
        self.add(model, new_in, cw, out_tok, cached, usd)
        if usd is not None:
            self.since = self.since if self.since is not None else {}
            self.since[model] = self.since.get(model, 0.0) + usd
        if not self.use_source:
            self.use_source = "result.usage"
        return True

    def see(self, ev: dict[str, Any]) -> None:
        t = ev.get("type")
        if t == "assistant" and isinstance(ev.get("message"), dict):
            au = ev["message"].get("usage")
            if isinstance(au, dict):
                ctx = _n(au.get("input_tokens")) + _n(au.get("cache_creation_input_tokens")) + _n(au.get("cache_read_input_tokens"))
                if ctx > 0:
                    self.last_context_tokens = ctx
        if t in ("board.run", "board.usage") and ev.get("engine") == CODEX:
            self.provider = CODEX
        if self.engine() == CODEX and t in ("board.run", "board.usage") and ev.get("serviceTier") in pricing.TIERS:
            self.service_tier = ev["serviceTier"]
        if t == "event_msg" and isinstance(ev.get("payload"), dict) and ev["payload"].get("type") == "token_count":
            ev = ev["payload"]
            t = "token_count"
        if t in ("board.run", "board.cloud", "board.engine") and ev.get("model"):
            self.model_hint = str(ev["model"])
        elif t == "system" and ev.get("subtype") == "init" and ev.get("model"):
            self.model_hint = str(ev["model"])
        if t == "board.session" and ev.get("engine") == ANTIGRAVITY:
            self.provider = ANTIGRAVITY
            self.session_id = str(ev.get("id") or self.session_id)
        if t == "board.cloud" and ev.get("provider"):
            self.provider = str(ev["provider"])
            self.where = "cloud"
        if t == "board.cloud" and ev.get("session") and not self.session_id:
            self.session_id = str(ev["session"])
        elif t == "thread.started" and ev.get("thread_id") and not self.session_id:
            self.session_id = str(ev["thread_id"])
        if t == "result" and isinstance(ev.get("usage"), dict) and self.last_context_tokens == 0:
            ru = ev["usage"]
            rctx = _n(ru.get("input_tokens")) + _n(ru.get("cache_creation_input_tokens")) + _n(ru.get("cache_read_input_tokens") or ru.get("cache_read_tokens"))
            if rctx > 0:
                self.last_context_tokens = rctx
        if t == "result" and isinstance(ev.get("modelUsage"), dict):
            n = 0
            for v in ev["modelUsage"].values():
                if isinstance(v, dict):
                    n += sum(_n(v.get(k)) for k in ("inputTokens", "cacheCreationInputTokens", "outputTokens"))
            self.claude = n
            self.last_cum = _usd_by_model(ev["modelUsage"])
            if isinstance(ev.get("model_usage_since_last_result"), dict):
                self.since = self.since if self.since is not None else {}
                for m, v in _usd_by_model(ev["model_usage_since_last_result"]).items():
                    self.since[m] = self.since.get(m, 0.0) + v
                self._add_claude(ev["model_usage_since_last_result"])
            elif self.fresh:
                self._add_claude(ev["modelUsage"])
            elif isinstance(ev.get("usage"), dict) and ev["usage"]:
                mu_keys = [str(k) for k in ev["modelUsage"]]
                model = self.model_hint if (self.model_hint and (not mu_keys or self.model_hint in mu_keys)) else (
                    mu_keys[0] if mu_keys else self.model_hint)
                if not self._add_result_usage(ev["usage"], model, claude_semantics=True):
                    self.use_ok = False
            else:
                self.use_ok = False
        elif t == "result" and isinstance(ev.get("board_usage"), dict):       # a cloud run (cloud_runner.py)
            bu = ev["board_usage"]
            by = bu.get("cost_by_model") if isinstance(bu.get("cost_by_model"), dict) else {}
            turn = bu.get("turn") if isinstance(bu.get("turn"), dict) else {}
            unpriced = set(bu.get("unpriced") or [])            # models the cloud runner has no price for: no dollars, not $0
            for m, a in turn.items():
                if isinstance(a, list) and len(a) >= 4:                       # [new input, output, cache writes, cache reads]
                    usd = None if m in unpriced else by.get(m)
                    if usd is None and m not in unpriced and len(turn) == 1 and isinstance(bu.get("model_cost_usd"), (int, float)):
                        usd = bu["model_cost_usd"]
                    if usd is None and m not in unpriced:     # a run from before cost_by_model: the board's own list prices
                        usd = usage_usd(str(m), {"inputTokens": a[0], "outputTokens": a[1], "cacheCreationInputTokens": a[2],
                                                 "cacheReadInputTokens": a[3]})
                    self.add(str(m), a[0], a[2], a[1], a[3], float(usd) if isinstance(usd, (int, float)) else None)
        elif t == "result" and isinstance(ev.get("usage"), dict) and not self.seen_board_usage:
            model = str(ev.get("model") or self.model_hint or "")
            # Claude and Antigravity report input without the cache reads (Antigravity: inputTokens + outputTokens +
            # cachedReadTokens == totalTokens, tests/fixtures/usage_streams/agy_acp_cache_read.jsonl); Codex includes them
            self._add_result_usage(ev["usage"], model,
                                   claude_semantics=CLAUDE in model.lower() or self.provider == ANTIGRAVITY)
        elif t in ("turn.completed", "token_count") and not self.seen_board_usage:
            if ev.get("source") == "board-usage":
                return  # Claude cloud's result carries this turn, broken down by model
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
                    self.cloud_zero = True
                    return  # native Cloud uses an all-zero placeholder
                if self.engine() != CODEX or self.use or not any(pricing.reported(u.get(k)) for k in ("input_tokens", "inputTokens", "output_tokens", "outputTokens")):
                    return  # an empty completion must not erase a preceding token_count
            last_u = info.get("last_token_usage") if isinstance(info.get("last_token_usage"), dict) else None
            if isinstance(last_u, dict):
                lctx = _n(last_u.get("input_tokens") or last_u.get("inputTokens"))
                if lctx > 0:
                    self.last_context_tokens = lctx
            elif self.last_context_tokens == 0:
                tctx = new_in + cached + cw
                if tctx > 0:
                    self.last_context_tokens = tctx
            self.session_id = str(ev.get("session") or self.session_id)
            if (self.resumed_codex or self.provider in (CODEX, ANTIGRAVITY)
                    or ev.get("session") or ev.get("cumulative") or t == "token_count") and ev.get("cumulative") is not False:
                self.codex_cum = True
                self.use.clear()
                self.price_sources.clear()
            elif ev.get("cumulative") is not False and self.session_id:
                # A fresh exec can become the first baseline when this session resumes.
                self.use_source = "turn.completed"
            self.add(str(ev.get("model") or u.get("model") or self.model_hint), new_in, cw,
                     out_tok, cached, None, _reasoning(u))
        elif t == "board.usage" and not ev.get("kind"):                       # a runner's own line (Codex, Pi, Antigravity)
            if isinstance(event_id := ev.get("usageEventId"), str):
                if event_id in self.usage_events:
                    return
                self.usage_events.add(event_id)
            if self.codex_cum and not self.seen_board_usage:
                self.use.clear()  # prefer runner deltas over a redundant stream snapshot
                self.price_sources.clear()
                self.codex_cum = False
            self.seen_board_usage = True
            if ev.get("scope") in ("session", "cumulative") or ev.get("cumulative"):
                self.codex_cum = True
                self.session_id = str(ev.get("session") or ev.get("thread_id") or self.session_id)
                self.use.clear()
                self.price_sources.clear()
            self.add(str(ev.get("model") or self.model_hint or ""), ev.get("in") or 0, ev.get("cw") or 0, ev.get("out") or 0,
                     ev.get("cr") or 0, ev["usd"] if isinstance(ev.get("usd"), (int, float)) else None, ev.get("re") or 0,
                     single_call=ev.get("singleCall") is True and not self.codex_cum)
            if ev.get("singleCall") is True or ev.get("engine") != CODEX:
                bctx = _n(ev.get("in")) + _n(ev.get("cw")) + _n(ev.get("cr"))
                if bctx > 0:
                    self.last_context_tokens = bctx
        elif t == "message_end" and isinstance(ev.get("message"), dict) and ev["message"].get("role") == "assistant":
            m = ev["message"]                                                  # Pi's print mode (the decision engine)
            u = m.get("usage") if isinstance(m.get("usage"), dict) else {}
            c = (u.get("cost") or {}).get("total") if isinstance(u.get("cost"), dict) else None
            if u:
                self.add("/".join(x for x in (str(m.get("provider") or ""), str(m.get("model") or "")) if x),
                         u.get("input") or 0, u.get("cacheWrite") or 0, u.get("output") or 0, u.get("cacheRead") or 0,
                         float(c) if isinstance(c, (int, float)) else None)
        if t == "result" and isinstance(ev.get("num_turns"), int):
            self.agent_turns += ev["num_turns"]          # each result line counts the turns since the one before

    def context_tokens(self) -> int:
        """Latest single-call active input context size (input + cache_write + cache_read) observed in this run."""
        return self.last_context_tokens

    def spend(self) -> dict[str, Any]:
        by = self.since if self.since is not None else self.last_cum
        if not by and self.use_ok:
            by = {m: r["usd"] for m, r in self.use.items() if r["usd"] is not None}
        out: dict[str, Any] = {"agentTurns": self.agent_turns} if self.agent_turns else {}
        if by:
            out.update(spend=round(sum(by.values()), 6), spendBy={m or "": round(v, 6) for m, v in by.items()})
        return out

    def fields(self) -> dict[str, Any]:
        if self.use_ok and self.use:
            tokens = sum(r["in"] + r["cw"] + r["out"] for r in self.use.values())
            out: dict[str, Any] = {
                "tokens": tokens,
                "cum": bool(self.codex_cum),
                "use": {m: {k: v for k, v in r.items() if k != "model"} for m, r in self.use.items()},
                **self.spend(),
            }
            if self.session_id:
                out["session"] = self.session_id
            if self.use_source:
                out["useSource"] = self.use_source
            if self.engine() == CODEX:
                out.update(usageStatus="reported", processedTokens=tokens + sum(r["cr"] for r in self.use.values()))
                if self.service_tier:
                    out["serviceTier"] = self.service_tier
                for model, u in out["use"].items():
                    sources = self.price_sources.get(model, set())
                    if u["usd"] is not None:
                        u["usd"] = round(u["usd"], 6)
                    if sources:
                        u["priceSource"] = next(iter(sources)) if len(sources) == 1 else "partial"
                        u["priceVersion"] = pricing.CODEX_PRICE_VERSION
                        if u["priceSource"] == pricing.FALLBACK_SOURCE:
                            u["priceModel"] = "gpt-5"
                        elif u["priceSource"] == "list price":
                            u["priceModel"] = model
            return out
        if self.engine() == CODEX and (self.where == "cloud" or (self.claude is None and self.use_ok)):
            # an identified Codex run with no usable counters says so, cloud or local
            return {"usageStatus": "unreported",
                    "usageReason": "cloud zero placeholder" if self.cloud_zero and self.where == "cloud" else "no token counters"}
        if self.claude is not None:
            return {"tokens": self.claude, "cum": True, **self.spend()}
        return {"tokens": self.turns, "cum": bool(self.codex_cum)} if self.turns else {}


def _primary(use: dict[str, Any]) -> int:
    return sum(_n(u.get("in")) + _n(u.get("cw")) + _n(u.get("out"))
               for u in use.values() if isinstance(u, dict))


def _difference(raw_use: dict[str, Any], prev_use: dict[str, Any], engine: str = "") -> dict[str, dict[str, Any]]:
    """Subtract counters by model, including snapshots whose model was previously unnamed. engine: whose default price
    stands in for a model with none (pricing.estimate_for)."""
    own_use: dict[str, dict[str, Any]] = {}
    for m, u in raw_use.items():
        if not isinstance(u, dict):
            continue
        pu = prev_use.get(m, {})
        if not pu and len(raw_use) == len(prev_use) == 1:
            pu = next(iter(prev_use.values()))
        row: dict[str, Any] = {
            "in": max(0, _n(u.get("in")) - _n(pu.get("in"))),
            "cw": max(0, _n(u.get("cw")) - _n(pu.get("cw"))),
            "out": max(0, _n(u.get("out")) - _n(pu.get("out"))),
            "cr": max(0, _n(u.get("cr")) - _n(pu.get("cr"))),
            "usd": None,
        }
        if u.get("re") or pu.get("re"):
            row["re"] = max(0, _n(u.get("re")) - _n(pu.get("re")))
        if pu and isinstance(u.get("usd"), (int, float)) and (not isinstance(pu.get("usd"), (int, float)) or m not in prev_use):
            if engine != CODEX:
                row["usd"] = pricing.estimate_for(engine, m, row["in"], row["cw"], row["out"], row["cr"])[0]
        elif isinstance(u.get("usd"), (int, float)):
            p_usd = float(pu["usd"]) if isinstance(pu.get("usd"), (int, float)) else 0.0
            row["usd"] = round(max(0.0, float(u["usd"]) - p_usd), 6)
        for field in ("priceSource", "priceVersion", "priceModel"):
            if field in u:
                row[field] = u[field]
        own_use[m] = row
    return own_use


def _session_delta(raw: dict[str, Any], previous: dict[str, Any] | None) -> dict[str, Any]:
    """Keep the original counters for the next run, but book only this run's share."""
    baseline = (previous.get("sessionUse") or previous["use"]) if previous else {}
    prior = _primary(baseline)
    use = _difference(raw["use"], {} if _primary(raw["use"]) < prior * 0.95 else baseline, raw.get("engine") or "")
    tokens = sum(u["in"] + u["cw"] + u["out"] for u in use.values())
    by = {m: u["usd"] for m, u in use.items() if u.get("usd") is not None}
    delta = dict(sessionUse=raw["use"], use=use, tokens=tokens, cum=False)
    if raw.get("engine") == CODEX:
        delta.update(processedTokens=tokens + sum(u["cr"] for u in use.values()), spend=None, spendBy={})
    if by:
        delta.update(spend=round(sum(by.values()), 6), spendBy=by)
    return delta


def codex_unreported(row: dict[str, Any]) -> bool:
    if row.get("usageStatus"):
        return row["usageStatus"] == "unreported"
    return (row.get("engine") == CODEX and row.get("where") == "cloud" and not row.get("tokens")
            and not any(u.get(k) for u in (row.get("use") or {}).values() for k in ("in", "cw", "out", "cr")))


def price_parts(row: dict[str, Any], use: dict[str, dict[str, Any]] | None) -> dict[str, float]:
    """Use booked component prices. Keep fallback estimates out of the known amount."""
    engine = str(row.get("engine") or CLAUDE)
    out: dict[str, float] = {}
    if row.get("suspect") or codex_unreported(row):
        return out
    if use:
        for model, u in use.items():
            source = price_source(engine, model, u)
            if isinstance(u.get("usd"), (int, float)):
                out[source] = out.get(source, 0.0) + float(u["usd"])
    elif engine != CODEX and isinstance(row.get("spend"), (int, float)):
        out[price_source(engine, "", {"usd": row["spend"]})] = float(row["spend"])
    elif engine in CAPS and caps_of(engine).paid and isinstance(row.get("cost"), (int, float)):
        out["billed estimate"] = float(row["cost"])
    return out


def log_tokens(path: pathlib.Path, *, fresh: bool = False, resumed_codex: bool = False, at: float = 0.0) -> dict[str, Any]:
    """TokenCount over a whole log (only the lines that can carry usage or model/session hints are parsed)."""
    tc = TokenCount(fresh=fresh, resumed_codex=resumed_codex, at=at)
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            if not tc.at:
                tc.at = os.fstat(f.fileno()).st_mtime
            for line in f:
                if ('"board.session"' in line or '"token_count"' in line or '"modelUsage"' in line or "turn.completed" in line or '"board.usage"' in line
                        or "board_usage" in line or '"usage"' in line or '"board.run"' in line
                        or '"board.cloud"' in line or '"board.engine"' in line or '"init"' in line
                        or '"thread.started"' in line):
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(ev, dict):
                        tc.see(ev)
    except OSError:
        pass
    return tc.fields()


def run_id_of(log_path: Any) -> str:
    stem = pathlib.Path(str(log_path)).stem
    return stem.split("-", 1)[1] if "-" in stem else stem


def head_facts(path: pathlib.Path) -> dict[str, Any]:
    """What a log's first lines say: Claude's model and folder, Codex's or the cloud runner's own lines."""
    out: dict[str, Any] = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f):
                if i > 80:
                    break
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                t = ev.get("type")
                if t == "board.run" and ev.get("engine") == CODEX:
                    out.update(engine=CODEX, model=ev.get("model"), serviceTier=ev.get("serviceTier"))
                elif t == "board.cloud":
                    out["cloud"] = True
                    out["provider"] = ev.get("provider")
                elif t == "board.session" and ev.get("engine") == ANTIGRAVITY:
                    out["engine"] = ANTIGRAVITY
                elif any(e.kind == "init" for e in events.read(ev)):
                    e = events.read(ev)[0]
                    out.setdefault("engine", events.CLAUDE)
                    out.setdefault("model", e.data.get("model"))
                    out.setdefault("cwd", e.data.get("cwd"))
                    break
                elif t == "board.note":
                    out.setdefault("note", True)
                elif shape := events.shape(ev):
                    if shape == events.CODEX or "engine" not in out:      # a Claude-shaped line only names Claude if nothing did
                        out.setdefault("engine", shape)
    except OSError:
        pass
    return out


def inspect_codex_log(path: pathlib.Path) -> tuple[bool, bool, bool, str]:
    """Return (has_turn_completed, has_board_usage, has_oscillation_spike, session_id) for one Codex log."""
    has_tc = has_bu = spike = False
    sid = ""
    prev_primary = 0
    saw_drop = False
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if "turn.completed" not in line and '"board.usage"' not in line and '"board.cloud"' not in line and '"thread.started"' not in line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                t = ev.get("type")
                if t == "board.cloud" and ev.get("session") and not sid:
                    sid = str(ev["session"])
                elif t == "thread.started" and ev.get("thread_id") and not sid:
                    sid = str(ev["thread_id"])
                elif t == "turn.completed" and ev.get("source") != "board-usage":
                    has_tc = True
                elif t == "board.usage" and not ev.get("kind"):
                    has_bu = True
                    prim = _n(ev.get("in")) + _n(ev.get("cw")) + _n(ev.get("out"))
                    if prev_primary > 0 and prim < prev_primary * 0.2:
                        saw_drop = True
                    if saw_drop and prim >= 50_000_000:
                        spike = True
                    prev_primary = prim
    except OSError:
        pass
    return has_tc, has_bu, spike, sid


def resolve_own_runs(runs: dict[str, dict[str, Any]]) -> dict[str, tuple[float | None, dict[str, dict[str, Any]] | None]]:
    """Derive each run's own (tokens, use) share.

    Runs with cum=True (resumed codex exec / codex cloud sessions, or legacy Claude running totals) are differenced
    against the previous run in the same (engine, session or thread) stream sorted by start time. If primary tokens
    drop by >5% (new session or compaction reset), the baseline resets to the new run's counts."""
    groups: dict[tuple[str, str], list[tuple[str, dict[str, Any]]]] = {}
    out: dict[str, tuple[float | None, dict[str, dict[str, Any]] | None]] = {}
    for rid, r in runs.items():
        if r.get("suspect") or codex_unreported(r):
            out[rid] = (None, None)
            continue
        eng = str(r.get("engine") or CLAUDE)
        key = (eng, str(r.get("session") or r.get("thread") or rid))
        groups.setdefault(key, []).append((rid, r))
    for items in groups.values():
        items.sort(key=lambda pair: (float(pair[1].get("at") or pair[1].get("end") or 0.0), pair[0]))
        prev_tok: float = 0.0
        prev_use: dict[str, dict[str, Any]] | None = None
        prev_primary: int = 0
        for rid, r in items:
            raw_use = r.get("use") if isinstance(r.get("use"), dict) and r["use"] else None
            tok = r.get("tokens")
            if r.get("cum") and r.get("kind") != "review":
                if raw_use is not None:
                    cur_primary = _primary(raw_use)
                    reset = prev_use is None or (prev_primary > 0 and cur_primary < prev_primary * 0.95)
                    own_use = _difference(raw_use, {} if reset else prev_use or {}, r.get("engine") or "")
                    prev_use = {m: dict(u) for m, u in raw_use.items() if isinstance(u, dict)}
                    prev_primary = cur_primary
                    own_tok = float(sum(u["in"] + u["cw"] + u["out"] for u in own_use.values()))
                    prev_tok = float(cur_primary)
                    out[rid] = (own_tok, own_use)
                elif isinstance(tok, (int, float)):
                    own_tok = float(tok) - prev_tok if tok >= prev_tok else float(tok)
                    prev_tok = float(tok)
                    out[rid] = (own_tok, None)
                else:
                    out[rid] = (None, None)
            else:
                # A non-cumulative first turn on a session (e.g. initial codex exec --cloud before resume) seeds the
                # baseline so a subsequent cum=True resumed turn subtracts turn 1 instead of counting turn 1 twice.
                if raw_use is not None and r.get("kind") != "review":
                    cur_primary = _primary(raw_use)
                    if prev_use is None:
                        prev_use = {m: dict(u) for m, u in raw_use.items() if isinstance(u, dict)}
                        prev_primary = cur_primary
                if isinstance(tok, (int, float)) and prev_tok == 0.0 and r.get("kind") != "review":
                    prev_tok = float(tok)
                out[rid] = (float(tok) if isinstance(tok, (int, float)) else None, raw_use)
    return out


primary_tokens = _primary
difference_use = _difference
session_delta = _session_delta
