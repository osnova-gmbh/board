"""Experiments built-in plugin: operational experimentation bookkeeping, loaded only when first used.

It owns four things and nothing else: hypotheses, model/task setups, trajectories (one recorded attempt of a setup
against a hypothesis) and the comparison metrics computed from them. Everything lives in the plugin's own
``<DATA>/plugins/experiments/data.json``.

It is deliberately standalone: it does not import ``board.experiments`` (whose package pulls in the DAG and federation
adapters), ``board.fleet`` or any dispatch code, and it never starts a process, thread or network call. The host
registers it through a lazy ``board.plugins.registry.LazyPlugin`` stand-in, so this module is not imported until the plugin starts or runs an
action. Reads and writes of ``data.json`` are serialised by one lock held only around local disk I/O.
"""
from __future__ import annotations

import math
import re
import statistics
import threading
import time
from collections.abc import Mapping, Sequence
from typing import Any

from ..host import BasePlugin, PluginContext
from . import manifests

MAX_HYPOTHESES = 200
MAX_SETUPS = 200
MAX_TRAJECTORIES = 2000          # oldest are dropped first, so data.json stays bounded
MAX_STEPS = 50
TEXT_LIMIT = 2000
NAME_LIMIT = 120
HYPOTHESIS_STATUSES = ("open", "supported", "refuted", "inconclusive")
SETUP_KINDS = ("model", "task")
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_LOCK = threading.RLock()        # guards read-modify-write of data.json across threads


def _text(value: Any, field: str, limit: int = TEXT_LIMIT, *, required: bool = False) -> str:
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    out = _CONTROL.sub("", value or "").strip()[:limit]
    if required and not out:
        raise ValueError(f"{field} is required")
    return out


def _ident(value: Any, field: str) -> str:
    out = _text(value, field, 64, required=True)
    if not _ID.match(out):
        raise ValueError(f"{field} must be 1-64 letters, digits, '.', '_' or '-'")
    return out


def _number(row: Mapping[str, Any], key: str) -> float | None:
    v = row.get(key)
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def _table(data: dict[str, Any], key: str) -> dict[str, Any]:
    raw = data.get(key)
    if not isinstance(raw, dict):
        raw = {}
        data[key] = raw
    return raw


def _mean(values: list[float]) -> float:
    return round(sum(values) / len(values), 4) if values else 0.0


def arm_metrics(trajectories: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Comparison numbers for one group of trajectories (pass rate, turns, latency, cost, tokens)."""
    total = len(trajectories)
    passed = sum(1 for t in trajectories if t.get("passed") is True)
    latencies = [v for t in trajectories if (v := _number(t, "latency_s")) is not None]
    cost = round(sum(_number(t, "cost_usd") or 0.0 for t in trajectories), 6)
    return {
        "trajectories": total,
        "passed": passed,
        "pass_rate": round(passed / total, 4) if total else 0.0,
        "mean_turns": _mean([_number(t, "turns") or 0.0 for t in trajectories]),
        "median_latency_s": round(statistics.median(latencies), 4) if latencies else 0.0,
        "total_cost_usd": cost,
        "cost_per_pass_usd": round(cost / passed, 6) if passed else None,
        "tokens_total": int(sum(_number(t, "tokens") or 0.0 for t in trajectories)),
    }


def compare(trajectories: Sequence[Mapping[str, Any]], baseline: str = "") -> dict[str, Any]:
    """Per-arm metrics, plus each arm's deltas against ``baseline`` (default: the arm with the most trajectories)."""
    arms: dict[str, list[Mapping[str, Any]]] = {}
    for t in trajectories:
        arms.setdefault(str(t.get("arm") or ""), []).append(t)
    metrics = {arm: arm_metrics(rows) for arm, rows in sorted(arms.items())}
    base = baseline if baseline in metrics else (max(metrics, key=lambda a: (metrics[a]["trajectories"], a)) if metrics else "")
    deltas: dict[str, dict[str, float]] = {}
    if base:
        for arm, m in metrics.items():
            if arm != base:
                deltas[arm] = {k: round(float(m[k]) - float(metrics[base][k]), 6)
                               for k in ("pass_rate", "mean_turns", "median_latency_s", "total_cost_usd", "tokens_total")}
    return {"baseline": base, "arms": metrics, "deltas": deltas}


class ExperimentsPlugin(BasePlugin):
    """Hypotheses, model/task setups, trajectories and comparison metrics, kept in the plugin's own data file."""

    manifest = manifests.EXPERIMENTS

    def describe(self) -> dict[str, Any]:
        return dict(manifests.EXPERIMENTS_SPEC)

    def status(self, ctx: PluginContext) -> dict[str, Any]:
        with _LOCK:
            data = ctx.load_data()
        return {"ok": True, "loaded": True, "hypotheses": len(_table(data, "hypotheses")),
                "setups": len(_table(data, "setups")), "trajectories": len(data.get("trajectories") or [])}

    def card(self, ctx: PluginContext) -> dict[str, Any]:
        with _LOCK:
            data = ctx.load_data()
        hyps = list(_table(data, "hypotheses").values())
        counts = {s: sum(1 for h in hyps if isinstance(h, dict) and h.get("status") == s) for s in HYPOTHESIS_STATUSES}
        n_traj = len(data.get("trajectories") or [])
        return {
            "pluginId": self.manifest.id,
            "title": self.manifest.name,
            "status": "ok",
            "headline": f"{len(hyps)} hypotheses · {n_traj} trajectories",
            "details": [f"{counts[s]} {s}" for s in HYPOTHESIS_STATUSES],
            "metrics": {**counts, "setups": len(_table(data, "setups")), "trajectories": n_traj},
            "actions": [],
            "updatedAt": None,
        }

    def handle_action(self, ctx: PluginContext, action: str, params: Mapping[str, Any]) -> dict[str, Any]:
        handler = getattr(self, f"_a_{action}", None) if re.fullmatch(r"[a-z_]+", action) else None
        if handler is None:
            raise ValueError(f"unknown experiments action: {action}")
        with _LOCK:
            return handler(ctx, dict(params or {}))

    # ---- hypotheses ----
    def _a_hypothesis_add(self, ctx: PluginContext, p: dict[str, Any]) -> dict[str, Any]:
        hid = _ident(p.get("id"), "id")
        data = ctx.load_data()
        table = _table(data, "hypotheses")
        if hid in table:
            raise ValueError(f"hypothesis already exists: {hid}")
        if len(table) >= MAX_HYPOTHESES:
            raise ValueError(f"at most {MAX_HYPOTHESES} hypotheses")
        row = {"id": hid, "statement": _text(p.get("statement"), "statement", required=True),
               "metric": _text(p.get("metric"), "metric", NAME_LIMIT), "status": "open", "notes": "", "createdAt": time.time()}
        table[hid] = row
        ctx.save_data(data)
        return {"ok": True, "hypothesis": row}

    def _a_hypothesis_update(self, ctx: PluginContext, p: dict[str, Any]) -> dict[str, Any]:
        hid = _ident(p.get("id"), "id")
        data = ctx.load_data()
        row = _table(data, "hypotheses").get(hid)
        if not isinstance(row, dict):
            raise ValueError(f"unknown hypothesis: {hid}")
        if "status" in p:
            if p["status"] not in HYPOTHESIS_STATUSES:
                raise ValueError(f"status must be one of {', '.join(HYPOTHESIS_STATUSES)}")
            row["status"] = p["status"]
        if "notes" in p:
            row["notes"] = _text(p["notes"], "notes")
        row["updatedAt"] = time.time()
        ctx.save_data(data)
        return {"ok": True, "hypothesis": row}

    def _a_hypotheses(self, ctx: PluginContext, p: dict[str, Any]) -> dict[str, Any]:
        rows = [h for h in _table(ctx.load_data(), "hypotheses").values() if isinstance(h, dict)]
        status = p.get("status")
        if status:
            rows = [h for h in rows if h.get("status") == status]
        return {"ok": True, "hypotheses": sorted(rows, key=lambda h: (h.get("createdAt") or 0, h.get("id") or ""))}

    # ---- model / task setups ----
    def _a_setup_add(self, ctx: PluginContext, p: dict[str, Any]) -> dict[str, Any]:
        sid = _ident(p.get("id"), "id")
        kind = p.get("kind")
        if kind not in SETUP_KINDS:
            raise ValueError(f"kind must be one of {', '.join(SETUP_KINDS)}")
        settings = p.get("settings") or {}
        if not isinstance(settings, dict) or len(settings) > 50:
            raise ValueError("settings must be an object with at most 50 keys")
        clean: dict[str, Any] = {}
        for k, v in settings.items():
            if not isinstance(v, (str, int, float, bool)) or (isinstance(v, float) and not math.isfinite(v)):
                raise ValueError("settings values must be strings, numbers or booleans")
            clean[_text(k, "settings key", NAME_LIMIT, required=True)] = _text(v, "settings value", 500) if isinstance(v, str) else v
        data = ctx.load_data()
        table = _table(data, "setups")
        if sid in table and not p.get("replace"):
            raise ValueError(f"setup already exists: {sid}")
        if sid not in table and len(table) >= MAX_SETUPS:
            raise ValueError(f"at most {MAX_SETUPS} setups")
        row = {"id": sid, "kind": kind, "name": _text(p.get("name"), "name", NAME_LIMIT) or sid, "settings": clean,
               "createdAt": time.time()}
        table[sid] = row
        ctx.save_data(data)
        return {"ok": True, "setup": row}

    def _a_setups(self, ctx: PluginContext, p: dict[str, Any]) -> dict[str, Any]:
        rows = [s for s in _table(ctx.load_data(), "setups").values() if isinstance(s, dict)]
        if p.get("kind"):
            rows = [s for s in rows if s.get("kind") == p["kind"]]
        return {"ok": True, "setups": sorted(rows, key=lambda s: s.get("id") or "")}

    # ---- trajectories ----
    def _a_trajectory_record(self, ctx: PluginContext, p: dict[str, Any]) -> dict[str, Any]:
        hid = _ident(p.get("hypothesis"), "hypothesis")
        data = ctx.load_data()
        if hid not in _table(data, "hypotheses"):
            raise ValueError(f"unknown hypothesis: {hid}")
        setups = _table(data, "setups")
        refs: dict[str, str] = {}
        for key in ("model", "task"):
            if p.get(key):
                ref = _ident(p[key], key)
                if not isinstance(setups.get(ref), dict) or setups[ref].get("kind") != key:
                    raise ValueError(f"unknown {key} setup: {ref}")
                refs[key] = ref
        row: dict[str, Any] = {"hypothesis": hid, "arm": _text(p.get("arm"), "arm", NAME_LIMIT, required=True), **refs,
                               "at": time.time()}
        if not isinstance(p.get("passed"), bool):
            raise ValueError("passed must be true or false")
        row["passed"] = p["passed"]
        for key in ("turns", "latency_s", "cost_usd", "tokens"):
            if key in p:
                v = _number(p, key)
                if v is None or v < 0:
                    raise ValueError(f"{key} must be a non-negative number")
                row[key] = v
        steps = p.get("steps") or []
        if not isinstance(steps, list):
            raise ValueError("steps must be a list of strings")
        row["steps"] = [_text(s, "step", 300) for s in steps[:MAX_STEPS]]
        traj = data.get("trajectories")
        if not isinstance(traj, list):
            traj = []
        traj.append(row)
        data["trajectories"] = traj[-MAX_TRAJECTORIES:]
        ctx.save_data(data)
        return {"ok": True, "trajectory": row, "count": len(data["trajectories"])}

    def _a_trajectories(self, ctx: PluginContext, p: dict[str, Any]) -> dict[str, Any]:
        rows = [t for t in (ctx.load_data().get("trajectories") or []) if isinstance(t, dict)]
        if p.get("hypothesis"):
            rows = [t for t in rows if t.get("hypothesis") == p["hypothesis"]]
        limit = p.get("limit")
        limit = limit if isinstance(limit, int) and not isinstance(limit, bool) and 0 < limit <= 500 else 100
        return {"ok": True, "trajectories": rows[-limit:]}

    # ---- comparison ----
    def _a_compare(self, ctx: PluginContext, p: dict[str, Any]) -> dict[str, Any]:
        hid = _ident(p.get("hypothesis"), "hypothesis")
        data = ctx.load_data()
        if hid not in _table(data, "hypotheses"):
            raise ValueError(f"unknown hypothesis: {hid}")
        rows = [t for t in (data.get("trajectories") or []) if isinstance(t, dict) and t.get("hypothesis") == hid]
        return {"ok": True, "hypothesis": hid, **compare(rows, _text(p.get("baseline"), "baseline", NAME_LIMIT))}
