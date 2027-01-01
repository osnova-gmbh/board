"""Configurable boundary and pre-idle auto-compaction policy, engine knobs, and E-004 telemetry helpers.

Core-layer module (imports only stdlib and board.config):
- Default mode is "off" (safe no-op: manual /compact stays untouched, no engine overrides emitted).
- Modes:
  - "off": disabled.
  - "boundary": compact at a clean turn boundary once active context >= boundary_threshold_tokens.
  - "pre_idle": compact an idle open thread inside its warm pre-expiry window [cache_ttl_s - pre_idle_lead_s, cache_ttl_s)
    (or after expiry when pre_idle_after_expiry=True) once active context >= pre_idle_threshold_tokens.
  - "both": enables both "boundary" and "pre_idle".
- Per-thread overrides under thread["compaction"] allow Experiment Engine E-004 to run concurrent A/B arms
  ("off" vs "boundary" vs "pre_idle") on one Board instance.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import os
from typing import Any

from .core import config

MODES = ("off", "boundary", "pre_idle", "both")
DEFAULT_MODE = "off"
DEFAULT_BOUNDARY_THRESHOLD = 275_000
DEFAULT_PRE_IDLE_THRESHOLD = 200_000
DEFAULT_CACHE_TTL_S = 3600
DEFAULT_PRE_IDLE_LEAD_S = 600
DEFAULT_COOLDOWN_S = 1800
MIN_THRESHOLD_TOKENS = 100_000
MAX_THRESHOLD_TOKENS = 1_000_000
MIN_CLAUDE_AUTO_COMPACT_WINDOW = 100_000
MAX_CLAUDE_AUTO_COMPACT_WINDOW = 1_000_000

# Model-invariant price ratios relative to base input price (Claude 5.5 pricing tier).
CACHE_READ_RATIO = 0.05
OUTPUT_PRICE_RATIO = 5.0
CACHE_WRITE_RATIOS = {"5m": 1.25, "1h": 2.0}


@dataclass(frozen=True)
class CompactionConfig:
    mode: str = DEFAULT_MODE
    boundary_threshold_tokens: int = DEFAULT_BOUNDARY_THRESHOLD
    pre_idle_threshold_tokens: int = DEFAULT_PRE_IDLE_THRESHOLD
    cache_ttl_s: int = DEFAULT_CACHE_TTL_S
    pre_idle_lead_s: int = DEFAULT_PRE_IDLE_LEAD_S
    pre_idle_after_expiry: bool = False
    cooldown_s: int = DEFAULT_COOLDOWN_S
    claude_auto_compact_window: int = 0
    claude_use_cli_flag: bool = False
    codex_post_turn_compact_pct: int = 0
    include_orch: bool = False
    experiment_arm: str = ""

    @property
    def enabled(self) -> bool:
        return self.mode != "off"

    @property
    def boundary_enabled(self) -> bool:
        return self.mode in ("boundary", "both")

    @property
    def pre_idle_enabled(self) -> bool:
        return self.mode in ("pre_idle", "both")


def _int_val(raw: Any, default: int, lo: int, hi: int) -> int:
    if isinstance(raw, bool) or raw is None or raw == "":
        return default
    try:
        v = int(float(raw))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def _bool_val(raw: Any, default: bool) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        s = raw.strip().lower()
        if s in ("1", "true", "yes", "on"):
            return True
        if s in ("0", "false", "no", "off"):
            return False
    return default


def _mode_val(raw: Any, default: str = DEFAULT_MODE) -> str:
    s = str(raw or "").strip().lower()
    return s if s in MODES else default


def _claude_window_val(raw: Any) -> int:
    if isinstance(raw, bool) or raw is None or raw == "":
        return 0
    try:
        v = int(float(raw))
    except (TypeError, ValueError):
        return 0
    if v <= 0:
        return 0
    return max(MIN_CLAUDE_AUTO_COMPACT_WINDOW, min(MAX_CLAUDE_AUTO_COMPACT_WINDOW, v))


def settings(
    thread: Mapping[str, Any] | None = None,
    *,
    raw_settings: Mapping[str, Any] | None = None,
) -> CompactionConfig:
    """Resolve effective compaction settings.

    Precedence (lowest to highest):
    1. Safe defaults (mode="off").
    2. board-settings.json "compaction" dict (or raw_settings when passed explicitly).
    3. BOARD_COMPACTION_MODE env var (only when raw_settings is None).
    4. Per-thread override in thread["compaction"] (for Experiment Engine E-004 A/B arms).
    """
    base_raw = raw_settings if raw_settings is not None else config.setting("compaction", {})
    merged: dict[str, Any] = dict(base_raw) if isinstance(base_raw, Mapping) else {}
    if raw_settings is None:
        env_mode = (os.environ.get("BOARD_COMPACTION_MODE") or "").strip().lower()
        if env_mode in MODES:
            merged["mode"] = env_mode
    thread_override = thread.get("compaction") if isinstance(thread, Mapping) else None
    if isinstance(thread_override, Mapping):
        merged.update(thread_override)

    cache_ttl_s = _int_val(merged.get("cache_ttl_s"), DEFAULT_CACHE_TTL_S, 60, 86_400)
    lead_default = min(DEFAULT_PRE_IDLE_LEAD_S, max(30, cache_ttl_s // 6))
    pre_idle_lead_s = _int_val(merged.get("pre_idle_lead_s"), lead_default, 30, max(30, cache_ttl_s))
    arm = str(merged.get("experiment_arm") or "").strip()[:80]
    return CompactionConfig(
        mode=_mode_val(merged.get("mode"), DEFAULT_MODE),
        boundary_threshold_tokens=_int_val(
            merged.get("boundary_threshold_tokens"),
            DEFAULT_BOUNDARY_THRESHOLD,
            MIN_THRESHOLD_TOKENS,
            MAX_THRESHOLD_TOKENS,
        ),
        pre_idle_threshold_tokens=_int_val(
            merged.get("pre_idle_threshold_tokens"),
            DEFAULT_PRE_IDLE_THRESHOLD,
            MIN_THRESHOLD_TOKENS,
            MAX_THRESHOLD_TOKENS,
        ),
        cache_ttl_s=cache_ttl_s,
        pre_idle_lead_s=pre_idle_lead_s,
        pre_idle_after_expiry=_bool_val(merged.get("pre_idle_after_expiry"), False),
        cooldown_s=_int_val(merged.get("cooldown_s"), DEFAULT_COOLDOWN_S, 0, 86_400),
        claude_auto_compact_window=_claude_window_val(merged.get("claude_auto_compact_window")),
        claude_use_cli_flag=_bool_val(merged.get("claude_use_cli_flag"), False),
        codex_post_turn_compact_pct=_int_val(merged.get("codex_post_turn_compact_pct"), 0, 0, 100),
        include_orch=_bool_val(merged.get("include_orch"), False),
        experiment_arm=arm,
    )


def break_even_calls(
    context_tokens: int,
    *,
    post_tokens: int = 40_000,
    summary_tokens: int = 8_000,
    cache_ttl: str = "1h",
    cache_read_ratio: float = CACHE_READ_RATIO,
    output_ratio: float = OUTPUT_PRICE_RATIO,
    rework_overhead: float = 0.0,
) -> float:
    """Subsequent warm-cache model calls required for a warm compaction to break even.

    N = (C * r + S * p_out + P * w_ttl) / ((C - P - rework_overhead * P) * r)
    Returns float('inf') when context_tokens cannot overcome post_tokens + rework overhead.
    """
    c = max(0, int(context_tokens))
    p = max(0, int(post_tokens))
    s = max(0, int(summary_tokens))
    r = max(1e-9, float(cache_read_ratio))
    w = CACHE_WRITE_RATIOS.get(cache_ttl, CACHE_WRITE_RATIOS["1h"])
    alpha = max(0.0, float(rework_overhead))
    effective_delta = c - p - alpha * p
    if effective_delta <= 0:
        return float("inf")
    compaction_cost = c * r + s * float(output_ratio) + p * w
    saving_per_call = effective_delta * r
    return compaction_cost / saving_per_call


def cache_state(last_activity_s: float | None, now_s: float, cfg: CompactionConfig | None = None) -> str:
    """Classify the prompt cache as 'warm', 'cold', or 'unknown' from idle elapsed time vs cache_ttl_s."""
    if not isinstance(last_activity_s, (int, float)) or last_activity_s <= 0:
        return "unknown"
    c = cfg or settings()
    idle_s = now_s - float(last_activity_s)
    if idle_s < 0:
        return "warm"
    return "warm" if idle_s < c.cache_ttl_s else "cold"


def _eligible_common(tid: str, thread: Mapping[str, Any], cfg: CompactionConfig, compactable: bool) -> str:
    """Return a non-empty skip reason if the thread is structurally ineligible for auto-compaction."""
    if tid == "ORCH" and not cfg.include_orch:
        return "orch_excluded"
    if thread.get("status") == "done":
        return "thread_done"
    if thread.get("cloud"):
        return "cloud_thread"
    if thread.get("kind") in ("review", "probe"):
        return f"kind_{thread.get('kind')}"
    if not compactable:
        return "not_compactable"
    return ""


FAILURE_BACKOFF_S = 900          # after a failed, stopped or unstartable compaction: no new attempt before this passed


def _cooldown_remaining(thread: Mapping[str, Any], now_s: float, cfg: CompactionConfig) -> float:
    attempt = thread.get("lastCompactionAttemptAt")
    if isinstance(attempt, (int, float)) and attempt > 0:
        wait = max(cfg.cooldown_s, FAILURE_BACKOFF_S) - (now_s - float(attempt))
        if wait > 0:
            return wait
    last_compact = thread.get("lastCompactedAt")
    if isinstance(last_compact, (int, float)) and last_compact > 0 and cfg.cooldown_s > 0:
        elapsed = now_s - float(last_compact)
        if elapsed < cfg.cooldown_s:
            return cfg.cooldown_s - elapsed
    return 0.0


def should_compact_boundary(
    tid: str,
    thread: Mapping[str, Any],
    *,
    context_tokens: int,
    now_s: float,
    has_queued: bool,
    compactable: bool = True,
    cfg: CompactionConfig | None = None,
) -> tuple[bool, str]:
    """Decide whether to trigger a turn-boundary compaction after a completed run."""
    c = cfg or settings(thread)
    if not c.boundary_enabled:
        return False, "mode_disabled"
    skip = _eligible_common(tid, thread, c, compactable)
    if skip:
        return False, skip
    if has_queued:
        return False, "followup_queued"
    ctx = max(0, int(context_tokens or 0))
    if ctx < c.boundary_threshold_tokens:
        return False, f"below_threshold:{ctx}<{c.boundary_threshold_tokens}"
    rem = _cooldown_remaining(thread, now_s, c)
    if rem > 0:
        return False, f"cooldown:{int(rem)}s"
    return True, f"boundary:ctx={ctx}>={c.boundary_threshold_tokens}"


def should_compact_pre_idle(
    tid: str,
    thread: Mapping[str, Any],
    *,
    now_s: float,
    has_queued: bool,
    busy: bool,
    compactable: bool = True,
    cfg: CompactionConfig | None = None,
) -> tuple[bool, str]:
    """Decide whether to trigger a pre-idle compaction on an idle thread before (or optionally after) cache expiry."""
    c = cfg or settings(thread)
    if not c.pre_idle_enabled:
        return False, "mode_disabled"
    skip = _eligible_common(tid, thread, c, compactable)
    if skip:
        return False, skip
    if busy or thread.get("run") == "running":
        return False, "thread_busy"
    if has_queued:
        return False, "followup_queued"
    if thread.get("deciding") or thread.get("held") or thread.get("hold") or thread.get("limit"):
        return False, "thread_blocked"
    ctx = max(0, int(thread.get("lastContextTokens") or 0))
    if ctx < c.pre_idle_threshold_tokens:
        return False, f"below_threshold:{ctx}<{c.pre_idle_threshold_tokens}"
    last_run = thread.get("lastRunEndedAt")
    if not isinstance(last_run, (int, float)) or last_run <= 0:
        return False, "no_last_run_timestamp"
    last_compact = thread.get("lastCompactedAt")
    if isinstance(last_compact, (int, float)) and last_compact >= float(last_run):
        return False, "already_compacted_since_last_run"
    attempt = thread.get("lastCompactionAttemptAt")
    if isinstance(attempt, (int, float)) and attempt >= float(last_run):
        return False, "attempted_since_last_run"
    rem = _cooldown_remaining(thread, now_s, c)
    if rem > 0:
        return False, f"cooldown:{int(rem)}s"
    idle_s = now_s - float(last_run)
    window_start = max(0, c.cache_ttl_s - c.pre_idle_lead_s)
    if idle_s < window_start:
        return False, f"not_idle_enough:{int(idle_s)}s<{window_start}s"
    if idle_s >= c.cache_ttl_s and not c.pre_idle_after_expiry:
        return False, f"cache_expired:{int(idle_s)}s>={c.cache_ttl_s}s"
    state = "warm" if idle_s < c.cache_ttl_s else "cold"
    return True, f"pre_idle:idle={int(idle_s)}s,cache={state},ctx={ctx}"


def claude_env(thread: Mapping[str, Any] | None = None, *, cfg: CompactionConfig | None = None) -> dict[str, str]:
    """Environment overrides for Claude Code auto-compaction window (empty when mode='off' or window unset)."""
    c = cfg or settings(thread)
    if not c.enabled or c.claude_auto_compact_window < MIN_CLAUDE_AUTO_COMPACT_WINDOW:
        return {}                # unset: runs.agent_env drops any inherited CLAUDE_CODE_AUTO_COMPACT_WINDOW
    return {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": str(c.claude_auto_compact_window)}


def claude_cli_args(thread: Mapping[str, Any] | None = None, *, cfg: CompactionConfig | None = None) -> list[str]:
    """Optional `--autocompact <tokens>` CLI flag for Claude Code (empty unless enabled + claude_use_cli_flag)."""
    c = cfg or settings(thread)
    if not c.enabled or not c.claude_use_cli_flag or c.claude_auto_compact_window < MIN_CLAUDE_AUTO_COMPACT_WINDOW:
        return []
    return ["--autocompact", str(c.claude_auto_compact_window)]


def codex_config_kv(thread: Mapping[str, Any] | None = None, *, cfg: CompactionConfig | None = None) -> list[str]:
    """Raw Codex `-c` key=value entries for post-turn compaction (empty when mode='off' or pct=0)."""
    c = cfg or settings(thread)
    if not c.enabled or c.codex_post_turn_compact_pct <= 0:
        return []
    return [f"model_post_turn_compact_threshold_percent={c.codex_post_turn_compact_pct}"]


def codex_cli_args(thread: Mapping[str, Any] | None = None, *, cfg: CompactionConfig | None = None) -> list[str]:
    """CLI flags (`-c key=value`) for `codex exec` post-turn compaction."""
    out: list[str] = []
    for kv in codex_config_kv(thread, cfg=cfg):
        out.extend(["-c", kv])
    return out


def overhead_from_fields(fields: Mapping[str, Any] | None) -> tuple[dict[str, int], float | None]:
    """Extract compaction token overhead ({in, cw, out, cr, total}) and USD from TokenCount.fields()."""
    parts = {"in": 0, "cw": 0, "out": 0, "cr": 0, "total": 0, "total_with_cr": 0}
    if not isinstance(fields, Mapping):
        return parts, None
    use = fields.get("use")
    usd_total = 0.0
    has_usd = False
    if isinstance(use, Mapping):
        for entry in use.values():
            if not isinstance(entry, Mapping):
                continue
            parts["in"] += max(0, int(entry.get("in") or 0))
            parts["cw"] += max(0, int(entry.get("cw") or 0))
            parts["out"] += max(0, int(entry.get("out") or 0))
            parts["cr"] += max(0, int(entry.get("cr") or 0))
            if isinstance(entry.get("usd"), (int, float)):
                usd_total += float(entry["usd"])
                has_usd = True
    parts["total"] = parts["in"] + parts["cw"] + parts["out"]            # uncached: the share maths keeps using it
    parts["total_with_cr"] = parts["total"] + parts["cr"]               # what the compaction read from the cache too
    if not has_usd and isinstance(fields.get("spend"), (int, float)):
        usd_total = float(fields["spend"])
        has_usd = True
    return parts, (round(usd_total, 6) if has_usd else None)


def summarize_events(
    compaction_rows: Iterable[Mapping[str, Any]],
    run_rows: Iterable[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Aggregate compaction telemetry and compute compaction token share per experiment arm (for E-004).

    compaction_token_share = compaction_overhead_tokens / (non_compact_run_tokens + compaction_overhead_tokens),
    directly comparable against the Hugging Face Legion ~23%-25% compaction overhead benchmark.
    """
    by_arm: dict[str, dict[str, Any]] = {}

    def bucket(arm: str) -> dict[str, Any]:
        return by_arm.setdefault(arm, {
            "arm": arm,
            "compactions": 0,
            "ok": 0,
            "failed": 0,
            "warm": 0,
            "cold": 0,
            "unknown_cache": 0,
            "by_trigger": {},
            "overhead_tokens": {"in": 0, "cw": 0, "out": 0, "cr": 0, "total": 0, "total_with_cr": 0},
            "overhead_usd": 0.0,
            "run_tokens": 0,
            "run_output_tokens": 0,
            "compaction_token_share": 0.0,
            "compaction_output_share": 0.0,
        })

    thread_arm: dict[str, str] = {}
    for ev in compaction_rows:
        if ev.get("ev") != "compaction":
            continue
        arm = str(ev.get("experimentArm") or "(default)")
        tid = str(ev.get("thread") or "")
        if tid and arm != "(default)":
            thread_arm[tid] = arm
        b = bucket(arm)
        b["compactions"] += 1
        if ev.get("ok"):
            b["ok"] += 1
        else:
            b["failed"] += 1
        cs = str(ev.get("cacheState") or "unknown")
        if cs == "warm":
            b["warm"] += 1
        elif cs == "cold":
            b["cold"] += 1
        else:
            b["unknown_cache"] += 1
        trig = str(ev.get("trigger") or "unknown")
        b["by_trigger"][trig] = b["by_trigger"].get(trig, 0) + 1
        ov = ev.get("overheadTokens")
        if isinstance(ov, Mapping):
            for k in ("in", "cw", "out", "cr", "total"):
                b["overhead_tokens"][k] += max(0, int(ov.get(k) or 0))
            b["overhead_tokens"]["total_with_cr"] += max(0, int(ov.get("total_with_cr") or 0)) or \
                max(0, int(ov.get("total") or 0)) + max(0, int(ov.get("cr") or 0))
        if isinstance(ev.get("overheadUsd"), (int, float)):
            b["overhead_usd"] = round(b["overhead_usd"] + float(ev["overheadUsd"]), 6)

    for r in run_rows:
        if r.get("kind") == "compact":
            continue
        tid = str(r.get("thread") or "")
        arm = str(r.get("experimentArm") or thread_arm.get(tid) or "(default)")
        b = bucket(arm)
        use = r.get("use")
        if isinstance(use, Mapping):
            for u in use.values():
                if isinstance(u, Mapping):
                    n_in = max(0, int(u.get("in") or 0))
                    n_cw = max(0, int(u.get("cw") or 0))
                    n_out = max(0, int(u.get("out") or 0))
                    b["run_tokens"] += n_in + n_cw + n_out
                    b["run_output_tokens"] += n_out
        elif isinstance(r.get("tokens"), (int, float)):
            b["run_tokens"] += max(0, int(r["tokens"]))

    totals_overhead: dict[str, int] = {"in": 0, "cw": 0, "out": 0, "cr": 0, "total": 0, "total_with_cr": 0}
    totals: dict[str, Any] = {
        "compactions": 0,
        "ok": 0,
        "failed": 0,
        "warm": 0,
        "cold": 0,
        "overhead_tokens": totals_overhead,
        "overhead_usd": 0.0,
        "run_tokens": 0,
        "run_output_tokens": 0,
        "compaction_token_share": 0.0,
        "compaction_output_share": 0.0,
    }
    for b in by_arm.values():
        denom = b["run_tokens"] + b["overhead_tokens"]["total"]
        b["compaction_token_share"] = round(b["overhead_tokens"]["total"] / denom, 6) if denom > 0 else 0.0
        out_denom = b["run_output_tokens"] + b["overhead_tokens"]["out"]
        b["compaction_output_share"] = round(b["overhead_tokens"]["out"] / out_denom, 6) if out_denom > 0 else 0.0
        totals["compactions"] += b["compactions"]
        totals["ok"] += b["ok"]
        totals["failed"] += b["failed"]
        totals["warm"] += b["warm"]
        totals["cold"] += b["cold"]
        totals["run_tokens"] += b["run_tokens"]
        totals["run_output_tokens"] += b["run_output_tokens"]
        totals["overhead_usd"] = round(totals["overhead_usd"] + b["overhead_usd"], 6)
        for k in ("in", "cw", "out", "cr", "total", "total_with_cr"):
            totals_overhead[k] += b["overhead_tokens"][k]

    all_denom = totals["run_tokens"] + totals_overhead["total"]
    totals["compaction_token_share"] = round(totals_overhead["total"] / all_denom, 6) if all_denom > 0 else 0.0
    all_out_denom = totals["run_output_tokens"] + totals_overhead["out"]
    totals["compaction_output_share"] = round(totals_overhead["out"] / all_out_denom, 6) if all_out_denom > 0 else 0.0
    return {"totals": totals, "by_arm": sorted(by_arm.values(), key=lambda x: x["arm"])}
