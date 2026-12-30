"""5-cap budget and stop-rule enforcer for experiments (usd, window_share, gh_calls, boards, hours)."""
from __future__ import annotations

import json
import pathlib
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from ..engines import usage as engine_usage

MAX_LOST_FRACTION = 0.20


@dataclass(frozen=True)
class BudgetCaps:
    usd: float
    window_share: float
    gh_calls: float
    boards: int
    hours: float
    max_real_runs: int = 6

    @classmethod
    def from_dict(cls, raw: dict[str, float], *, max_real_runs: int = 6) -> BudgetCaps:
        return cls(
            usd=float(raw["usd"]),
            window_share=float(raw["window_share"]),
            gh_calls=float(raw["gh_calls"]),
            boards=int(raw["boards"]),
            hours=float(raw["hours"]),
            max_real_runs=int(raw.get("max_real_runs", max_real_runs)),
        )


@dataclass(frozen=True)
class BudgetSnapshot:
    usd: float = 0.0
    window_share: float = 0.0
    gh_calls: int = 0
    boards: int = 0
    real_runs: int = 0
    hours: float = 0.0
    lost_runs: int = 0
    total_runs: int = 0


def check_budget(caps: BudgetCaps, snap: BudgetSnapshot) -> str | None:
    """Return a concise stop reason if any of the 5 caps (or real-run cap) is reached or exceeded."""
    if snap.usd >= caps.usd and caps.usd >= 0 and (caps.usd > 0 or snap.usd > 0):
        return f"budget cap hit: usd {snap.usd:.2f} >= {caps.usd:.2f}"
    if snap.window_share >= caps.window_share and caps.window_share >= 0 and (caps.window_share > 0 or snap.window_share > 0):
        return f"budget cap hit: window_share {snap.window_share:.4f} >= {caps.window_share:.4f}"
    if snap.gh_calls > caps.gh_calls:
        return f"budget cap hit: gh_calls {snap.gh_calls} > {int(caps.gh_calls)}"
    if snap.boards > caps.boards:
        return f"budget cap hit: boards {snap.boards} > {caps.boards}"
    if snap.real_runs >= caps.max_real_runs:
        return f"budget cap hit: real_runs {snap.real_runs} >= {caps.max_real_runs}"
    if snap.hours >= caps.hours:
        return f"budget cap hit: hours {snap.hours:.2f} >= {caps.hours:.2f}"
    return None


def check_stop_rules(
    caps: BudgetCaps,
    snap: BudgetSnapshot,
    *,
    canary_ok: bool = True,
    canary_reason: str = "",
    drifted_parts: list[str] | None = None,
    wall_breach: str = "",
    early_decided_reason: str = "",
) -> tuple[str, str] | None:
    """Evaluate all stop rules in priority order; returns (verdict, reason) or None to keep running."""
    if wall_breach:
        return ("invalid", f"guardrail wall breach: {wall_breach}")
    if not canary_ok:
        return ("invalid", f"canary failed: {canary_reason or 'invariant mismatch'}")
    if drifted_parts:
        return ("invalid", f"non-factor fingerprint drift: {', '.join(sorted(drifted_parts))}")
    if snap.total_runs > 0 and (snap.lost_runs / snap.total_runs) > MAX_LOST_FRACTION:
        return ("invalid", f"lost runs exceeded 20%: {snap.lost_runs}/{snap.total_runs}")
    if hit := check_budget(caps, snap):
        return ("stopped", hit)
    if early_decided_reason:
        return ("stopped", f"early stop: {early_decided_reason}")
    return None


def _merge_usage_file(path: pathlib.Path) -> dict[str, dict[str, Any]]:
    runs: dict[str, dict[str, Any]] = {}
    if not path.is_file():
        return runs
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        rid = str(row.get("run") or "")
        if not rid:
            continue
        ev = row.get("ev")
        cur = runs.setdefault(rid, {})
        if ev == "start":
            cur.update(row)
        elif ev == "update":
            cur.update({k: v for k, v in row.items() if k != "ev"})
        elif ev == "end":
            cur.update({k: v for k, v in row.items() if k != "ev"})
            cur["end"] = True
    return runs


def collect_spend_from_usage(data_dirs: Iterable[pathlib.Path]) -> float:
    """Sum own-run estimated USD across arm data folders without double-counting cumulative Claude totals."""
    total = 0.0
    for data_dir in data_dirs:
        runs = _merge_usage_file(pathlib.Path(data_dir) / "usage.jsonl")
        timed = {rid: r for rid, r in runs.items() if isinstance(r.get("at"), (int, float))}
        resolved = engine_usage.resolve_own_runs(timed)
        for rid, r in timed.items():
            _, own_use = resolved.get(rid, (None, None))
            parts = engine_usage.price_parts(r, own_use)
            known = engine_usage.known_price(parts)
            if known is not None:
                total += known
    return round(total, 6)


def count_gh_calls(log_paths: Iterable[pathlib.Path]) -> int:
    """Count recorded gh invocations across fake_gh log files."""
    total = 0
    for path in log_paths:
        p = pathlib.Path(path)
        if not p.is_file():
            continue
        try:
            total += sum(1 for line in p.read_text(encoding="utf-8", errors="replace").splitlines() if line.strip())
        except OSError:
            continue
    return total
