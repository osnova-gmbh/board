"""Validated, atomic edits to the run settings exposed by the four-tab Settings sheet.

Preserves unrelated keys and refuses to overwrite an unreadable user settings file.
Policy authority and protected paths remain in policy.py and policy.json.
"""
from __future__ import annotations

import json
import math
import os
import re
import tempfile
import threading
from typing import Any

from . import agents, agy_vm_limit, compaction, config, diskjobs, engines, federation, policy, pr_sweep, reset_schedule, rounds, runs, selfupdate, store, trunk_webhooks

ENGINES = [engines.CODEX, engines.CLAUDE, engines.ANTIGRAVITY, engines.PI]
_save_lock = threading.Lock()

# Three top-level bulk presets for Settings -> Decisions.
# Each preset sets sensible defaults across policy.json and board-settings.json
# while keeping every individual rule and delay editable afterwards.
DECISION_PRESETS: list[dict[str, Any]] = [
    {
        "id": "restrict",
        "title": "Restrict everything",
        "about": "Ask you on merges, pushes, and external actions; no auto-accept.",
        "policy": {"preset": "strict", "classes": {"push-feature": "user"}},
        "settings": {
            "auto_accept_complete": False,
            "auto_accept_complete_after_minutes": 0,
            "events.levels.now.delay_s": 0,
            "events.levels.soon.delay_s": 300,
            "events.levels.digest.delay_s": 1800,
        },
    },
    {
        "id": "approve",
        "title": "Approve for me",
        "about": "Routine work and verified PRs proceed autonomously; you confirm major releases and accept completed threads.",
        "policy": {"preset": "balanced", "classes": {"merge-pr": "orchestrator"}},
        "settings": {
            "auto_accept_complete": False,
            "auto_accept_complete_after_minutes": 0,
            "events.levels.now.delay_s": 0,
            "events.levels.soon.delay_s": 600,
            "events.levels.digest.delay_s": 3600,
        },
    },
    {
        "id": "yolo",
        "title": "YOLO / Turbo",
        "about": "Maximum autonomy: auto-approve routine actions and enable guarded auto-accept for completed threads.",
        "policy": {"preset": "hands-off", "classes": {"close-thread": "orchestrator"}},
        "settings": {
            "auto_accept_complete": True,
            "auto_accept_complete_after_minutes": 0,
            "events.levels.now.delay_s": 0,
            "events.levels.soon.delay_s": 600,
            "events.levels.digest.delay_s": 3600,
        },
    },
]
DECISION_PRESET_BY_ID: dict[str, dict[str, Any]] = {p["id"]: p for p in DECISION_PRESETS}


def _s(key: str, group: str, title: str, kind: str, default: Any, **extra: Any) -> dict[str, Any]:
    return {"key": key, "group": group, "title": title, "type": kind, "default": default, **extra}


def _housekeeping_entries() -> list[dict[str, Any]]:
    """The Housekeeping section: each opt-in job of board/housekeeping.py (off until switched on) and its thresholds."""
    from . import housekeeping
    out = [_s(f"housekeeping.jobs.{j.name}", "Housekeeping", f"{j.title}: run on its schedule", "bool", False)
           for j in housekeeping.JOBS if j.kind in ("memory", "files")]
    out += [
        _s("housekeeping.worktreeDays", "Housekeeping", "Old work copies: older than (days)", "number",
           diskjobs.WORKTREE_DAYS, min=1, max=365),
        _s("housekeeping.scratchDays", "Housekeeping", "Old scratch: older than (days)", "number",
           diskjobs.SCRATCH_DAYS, min=1, max=365),
        _s("housekeeping.backupDays", "Housekeeping", "Old data backups: older than (days)", "number",
           diskjobs.BACKUP_DAYS, min=1, max=3650),
        _s("housekeeping.backupsKeep", "Housekeeping", "Old data backups: newest to always keep", "int",
           diskjobs.BACKUPS_KEEP, min=1, max=1000),
    ]
    return out


def catalog() -> list[dict[str, Any]]:
    out = [
        _s("agents", "Runs", "Primary engine", "choice", engines.CODEX, options=ENGINES),
        _s("default_where", "Runs", "Work threads location", "choice", "cloud", options=["cloud", "local"]),
        _s("orch_where", "Runs", "Orchestrator (ORCH) location", "choice", "local", options=["local", "cloud"]),
        _s("continuity.order.work", "Runs", "Work failover order", "order",
           [engines.CODEX, engines.CLAUDE, engines.ANTIGRAVITY, engines.PI], options=ENGINES),
        _s("local_runs_max", "Runs", "Local concurrency cap", "int", config.LOCAL_RUNS_MAX, min=0, max=256),
        _s("test_workers", "Runs", "Test workers (pytest -n for local checks)", "int", config.TEST_WORKERS, min=1, max=64),
        _s("local_free_mb_min", "Runs", "Free memory floor for a new local run (MB)", "int", config.LOCAL_FREE_MB_MIN, min=0, max=1048576),
        _s("antigravity_cloud_project", "Runs", "Antigravity cloud project", "text", ""),
        _s("board_name", "Runs", "Board name for public GitHub repair claims", "text", config.repair_name()),
        _s("self_update.mode", "Runs", "Board self-update", "choice", selfupdate.mode(), options=["off", "manual", "auto"]),
        # this board's place in a fleet (board/federation.py): off unless the owner switches it here
        _s("federation.mode", "Runs", "Fleet federation (this board's role)", "choice", "off", options=list(federation.MODES)),
        _s("state:rounds.on", "Runs", "Orchestrator review round", "bool", True),
        _s("state:rounds.every_min", "Runs", "Review round interval (minutes)", "int", 15, min=5, max=1440),
        _s("merge_queue.default", "Runs", "Merge queue", "choice", "direct", options=["direct", "trunk", "auto"]),
        _s("merge_queue.repos", "Runs", "Per-repository merge queue overrides", "mapping", {}),
        _s("trunk_reconcile_minutes", "Runs", "Trunk reconcile interval (minutes; 0 = off)", "int",
           trunk_webhooks.DEFAULT_RECONCILE_MINUTES, min=0, max=1440),
        _s("pr_unqueued_minutes", "Runs", "PR sweep unqueued threshold (minutes)", "int", 10, min=0, max=1440),
        _s("pr_stale_hours", "Runs", "PR sweep stale threshold (hours)", "int", 24, min=1, max=8760),
    ]
    for key, title, default in [
        ("models.small", "Claude · small / normal (Sonnet)", agents.CLAUDE_SONNET),
        ("models.medium", "Claude · medium (Sonnet)", agents.CLAUDE_SONNET),
        ("models.large", "Claude · large, unsized, orchestrator, reviews (Opus)", agents.CLAUDE_OPUS),
        ("models.hierarchical", "Claude · complex (Opus)", agents.CLAUDE_OPUS),
        ("codex_model_small", "Codex · small / normal (Sol)", "gpt-6.1-sol"),
        ("codex_model_large", "Codex · large / complex (Astra)", "gpt-6.3-astra"),
        ("antigravity_model", "Antigravity / Gemini · default (Neon)", "gemini-4-neon"),
        ("antigravity_model_large", "Antigravity / Gemini · optional large tier", ""),
        ("pi_model", "Pi · default (DeepSeek, both tiers)", config.PI_MODEL),
    ]:
        out.append(_s(key, "Runs", title, "model", default))
    # Claude's reasoning effort by the model a thread runs on (agents.thread_effort); a brief's own "effort" or
    # "ultracode" wins
    for family, default in agents.CLAUDE_MODEL_EFFORT.items():
        out.append(_s(f"effort.{family}", "Runs", f"Claude effort · {family.capitalize()}", "choice", default,
                      options=list(agents.CLAUDE_EFFORTS)))
    out += [
        _s("review_routing.mode", "Reviews", "Reviewer routing", "choice", "auto", options=["auto", "matrix"]),
        _s("review_routing.matrix", "Reviews", "From → to", "routes", {engines.CODEX: engines.CLAUDE, engines.CLAUDE: engines.ANTIGRAVITY, engines.ANTIGRAVITY: engines.CODEX, engines.PI: engines.CODEX}),
        _s("vision_order", "Reviews", "Vision critic priority", "order", [engines.ANTIGRAVITY, engines.CLAUDE, engines.CODEX], options=ENGINES[:-1]),
        _s("continuity.quota", "Limits & Safety", "Route by quota when continuity is enabled", "bool", True),
        _s("continuity.yellow", "Limits & Safety", "Yellow · route new work at (%)", "number", 80, min=1, max=99),
        _s("continuity.red", "Limits & Safety", "Red · hand over at (%)", "number", 95, min=1, max=100),
        _s("continuity.quota_probes", "Limits & Safety", "Refresh idle quota readings", "bool", True),
        _s("continuity.probe_minutes", "Limits & Safety", "Retry out engines (30–60 minutes, 0 = off)", "int", 45, max=60),
        _s("continuity.cost_caps_usd.pi.per_thread", "Limits & Safety", "Pi per-thread cap (USD)", "number", 5, min=0),
        _s("continuity.cost_caps_usd.pi.per_day", "Limits & Safety", "Pi per-day cap (USD)", "number", 20, min=0),
        _s("continuity.cost_caps_usd.codex.per_thread", "Limits & Safety", "Codex per-thread cap (USD, API-equivalent; 0 = none)", "number", 0, min=0),
        _s("continuity.cost_caps_usd.codex.per_day", "Limits & Safety", "Codex per-day cap (USD, API-equivalent; 0 = none)", "number", 0, min=0),
        _s("continuity.cost_caps_usd.antigravity.per_thread", "Limits & Safety", "Antigravity per-thread cap (USD, API-equivalent; 0 = none)", "number", 0, min=0),
        _s("continuity.cost_caps_usd.antigravity.per_day", "Limits & Safety", "Antigravity per-day cap (USD, API-equivalent; 0 = none)", "number", 0, min=0),
        _s("agy_cloud_vm.vm_daily_limit", "Limits & Safety", "Antigravity cloud VMs: daily launch limit (0 = none)", "int", 0, min=0, max=100000),
        _s("agy_cloud_vm.overflow_policy", "Limits & Safety", "Antigravity cloud VMs: past the limit", "choice", "auto",
           options=list(agy_vm_limit.POLICIES)),
        _s("agy_cloud_vm.fallbacks", "Limits & Safety", "Antigravity cloud VMs: fallback engines (in order)", "order",
           list(agy_vm_limit.DEFAULT_FALLBACKS), options=[engines.CLAUDE, engines.CODEX]),
        _s("agy_cloud_vm.local_min_free_mb", "Limits & Safety", "Antigravity cloud VMs: free memory a local run needs (MB)", "int",
           agy_vm_limit.DEFAULT_LOCAL_MIN_FREE_MB, min=256, max=1048576),
        _s("storage.warn_free_gb", "Limits & Safety", "Low-disk warning threshold (GB)", "number", 15, min=0, max=10000),
        _s("storage.critical_free_gb", "Limits & Safety", "Low-disk critical threshold (GB)", "number", 5, min=0, max=10000),
        _s("storage.warn_pct_max_free_gb", "Limits & Safety", "Low-disk warning % ceiling (GB; 0 = uncapped)", "number", 50, min=0, max=10000),
        _s("storage.critical_pct_max_free_gb", "Limits & Safety", "Low-disk critical % ceiling (GB; 0 = uncapped)", "number", 25, min=0, max=10000),
        _s("storage.worktree_min_age_hours", "Limits & Safety", "Merged worktree cleanup age (hours)", "int", 24, min=1, max=8760),
        _s("storage.artifacts_min_age_hours", "Limits & Safety", "Artifacts & scratch cleanup age (hours)", "int", 72, min=1, max=8760),
        _s("storage.cache_min_age_hours", "Limits & Safety", "Tool cache cleanup age (hours)", "int", 168, min=1, max=8760),
        _s("storage.agy_cli_cleanup", "Limits & Safety", "Prune aged Antigravity CLI history (conversations & brain)", "bool", False),
        _s("storage.agy_cli_min_age_days", "Limits & Safety", "Antigravity CLI history cleanup age (days)", "int", 14, min=1, max=3650),
        _s("compaction.mode", "Limits & Safety", "Auto-compaction mode", "choice", compaction.DEFAULT_MODE, options=list(compaction.MODES)),
        _s("compaction.boundary_threshold_tokens", "Limits & Safety", "Boundary auto-compaction threshold (tokens)", "int",
           compaction.DEFAULT_BOUNDARY_THRESHOLD, min=compaction.MIN_THRESHOLD_TOKENS, max=compaction.MAX_THRESHOLD_TOKENS),
        _s("compaction.pre_idle_threshold_tokens", "Limits & Safety", "Pre-idle auto-compaction threshold (tokens)", "int",
           compaction.DEFAULT_PRE_IDLE_THRESHOLD, min=compaction.MIN_THRESHOLD_TOKENS, max=compaction.MAX_THRESHOLD_TOKENS),
        _s("compaction.cache_ttl_s", "Limits & Safety", "Prompt cache TTL for pre-idle compaction (seconds)", "int",
           compaction.DEFAULT_CACHE_TTL_S, min=60, max=86400),
        _s("compaction.pre_idle_lead_s", "Limits & Safety", "Pre-idle compaction lead before cache expiry (seconds)", "int",
           compaction.DEFAULT_PRE_IDLE_LEAD_S, min=30, max=3600),
        _s("compaction.pre_idle_after_expiry", "Limits & Safety", "Allow pre-idle compaction after cache expiry (cold)", "bool", False),
        _s("compaction.cooldown_s", "Limits & Safety", "Minimum seconds between auto-compactions per thread", "int",
           compaction.DEFAULT_COOLDOWN_S, min=0, max=86400),
        _s("compaction.claude_auto_compact_window", "Limits & Safety", "Claude auto-compact window override (tokens; 0 = unset)", "int",
           0, min=0, max=compaction.MAX_CLAUDE_AUTO_COMPACT_WINDOW),
        _s("compaction.claude_use_cli_flag", "Limits & Safety", "Pass --autocompact CLI flag to Claude", "bool", False),
        _s("compaction.codex_post_turn_compact_pct", "Limits & Safety", "Codex post-turn compact threshold (%, 0 = unset)", "int",
           0, min=0, max=100),
        _s("compaction.include_orch", "Limits & Safety", "Include ORCH in auto-compaction", "bool", False),
        _s("compaction.experiment_arm", "Limits & Safety", "Compaction experiment arm tag (e.g. E-004:boundary)", "text", ""),
        _s("auto_accept_complete", "Decisions", "Guarded auto-accept completed threads", "bool", False),
        _s("auto_accept_complete_after_minutes", "Decisions", "Auto-accept completed threads after (minutes; 0 = off, or immediate when enabled)", "int", 0, min=0, max=10080),
    ]
    out += _housekeeping_entries()
    for level in ("now", "soon", "digest"):
        out.append(_s(f"events.levels.{level}.delay_s", "Decisions", f"{level} notification delay (seconds)", "int", {"now": 0, "soon": 600, "digest": 3600}[level], min=0, max=86400))
    return out


# These settings are documented in the JSON example and editable through the settings API.
# Preferring expiring quota is opt-in. The calendar alone never changes Green routing.
RESET_SETTINGS = {s["key"]: s for s in (
    _s("continuity.reset_schedule", "Limits & Safety", "Subscription reset calendar", "reset_schedule", {}),
    _s("continuity.reset_probe_minutes", "Limits & Safety", "Near-reset probe interval (minutes)",
       "int", reset_schedule.RESET_PROBE_MINUTES, min=2, max=30),
    _s("continuity.probe_claude", "Limits & Safety", "Check Claude when idle near a reset", "bool", True),
    _s("continuity.burn_before_reset_hours", "Limits & Safety", "Spare quota run-up (hours)",
       "number", reset_schedule.BURN_BEFORE_RESET_HOURS, min=0),
    _s("continuity.prefer_expiring_quota", "Limits & Safety", "Prefer expiring Green quota", "bool", False),
    # Supervisor reserve and build-pool cycling are off until set: 0 % keeps the supervisor engine open to all work.
    _s("continuity.supervisor_reserve_pct", "Limits & Safety", "Supervisor reserve · no new work on it from (%, 0 = off)",
       "int", 0, min=0, max=100),
    _s("continuity.supervisor_engine", "Limits & Safety", "Supervisor engine (empty = the orchestrator's engine)",
       "choice", "", options=["", *ENGINES]),
    _s("continuity.supervisor_allow_work_fallback", "Limits & Safety",
       "Supervisor takes work when every other build engine is Red or out", "bool", False),
    _s("continuity.pool_cycling", "Limits & Safety", "Park work until a reset when every build engine is Red or out",
       "bool", False),
)}


def by_key(key: str) -> dict[str, Any] | None:
    return RESET_SETTINGS.get(key) or next((s for s in catalog() if s["key"] == key), None)


def _read() -> tuple[dict[str, Any], str]:
    """board-settings.json as an object, and why it can't be used ('' when it can). Its example while it is missing."""
    src = config.SETTINGS_FILE if config.SETTINGS_FILE.exists() else config._FOLDER / "board-settings.example.json"
    try:
        raw = json.loads(src.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, ""
    except (OSError, ValueError) as e:
        return {}, f"board-settings.json can't be read ({type(e).__name__}): fix or remove it first"
    if not isinstance(raw, dict):
        return {}, "board-settings.json is not an object: fix or remove it first"
    if isinstance(raw.get("merge_queue"), str):
        raw["merge_queue"] = {"default": raw["merge_queue"], "repos": {}}
    return raw, ""


def _get(d: Any, path: list[str]) -> Any:
    for p in path:
        if not isinstance(d, dict):
            return None
        d = d.get(p)
    return d


def _state_value(key: str) -> Any:
    v = rounds.fast_view()
    return v["on"] if key == "state:rounds.on" else v["every_min"]


def current(raw: dict[str, Any], s: dict[str, Any]) -> tuple[Any, bool]:
    """The value in force and whether it is set in the file (False: the default applies)."""
    if s["key"].startswith("state:"):
        v = _state_value(s["key"])
        return v, v != s["default"]
    v = _get(raw, s["key"].split("."))
    if s["key"] == "board_name":
        return config.repair_name(v), bool(isinstance(v, str) and v.strip())
    if s["key"].startswith("events.levels.") and v is None and isinstance(_get(raw, ["events", "levels"]), dict) \
            and _get(raw, ["events", "levels"]):
        return s["default"], False                   # the file names its own levels without this one
    if v is None or (s["type"] in ("model", "text") and v == "") or (s["type"] == "list" and v == []):
        return s["default"], False
    return v, True


def _active_decision_preset(raw: dict[str, Any]) -> str:
    """Return the active bulk Decision preset id ('restrict' | 'approve' | 'yolo'), or '' if customized."""
    pol = policy.load()
    cat_by_key = {s["key"]: s for s in catalog()}
    for preset in DECISION_PRESETS:
        p_pol = preset["policy"]
        p_set = preset["settings"]
        if pol.get("preset") != p_pol["preset"]:
            continue
        if (pol.get("moved") or {}) != p_pol["classes"]:
            continue
        matched = True
        for key, expected in p_set.items():
            item = cat_by_key.get(key)
            if not item:
                matched = False
                break
            val, _ = current(raw, item)
            if item["type"] == "bool":
                if bool(val) != bool(expected):
                    matched = False
                    break
            elif item["type"] == "int":
                try:
                    if int(val) != int(expected):
                        matched = False
                        break
                except (TypeError, ValueError):
                    matched = False
                    break
            elif val != expected:
                matched = False
                break
        if matched:
            return str(preset["id"])
    return ""


def describe() -> dict[str, Any]:
    raw, why = _read()
    cat = catalog()
    primary = agents.agents_setting()
    items = []
    for s in cat:
        v, own = current(raw, s)
        extra: dict[str, Any] = {}
        if s["key"] == "agents":
            v = primary
        elif s["key"] == "self_update.mode":
            v = selfupdate.mode()
        elif s["key"] == "federation.mode":
            v = federation.mode_of(raw.get("federation"))
        elif s["key"] == "continuity.order.work" and not own:
            v = [primary, *[e for e in ENGINES if e != primary]]
        elif s["key"] in ("pr_unqueued_minutes", "pr_stale_hours"):
            # Compare edits against the runtime value so saving another field cannot activate a numeric string.
            v = pr_sweep.threshold_value(v, s["default"])
        elif s["key"] == "trunk_reconcile_minutes":
            v = trunk_webhooks.saved_reconcile_minutes(raw)
            env_val = (os.environ.get("BOARD_TRUNK_RECONCILE_MINUTES") or "").strip()
            if env_val:
                extra["env_override"] = {
                    "var": "BOARD_TRUNK_RECONCILE_MINUTES",
                    "value": env_val,
                    "effective": trunk_webhooks.parse_reconcile_minutes(env_val),
                }
        items.append({**s, "value": v, "set": own, **extra})
    groups: list[dict[str, Any]] = []
    for it in items:
        if not groups or groups[-1]["name"] != it["group"]:
            groups.append({"name": it["group"], "items": []})
        groups[-1]["items"].append(it)
    active = runs.local_running_fast()
    presets = [{"id": p["id"], "title": p["title"], "about": p["about"], "settings": dict(p["settings"]),
                "policy": {"preset": p["policy"]["preset"], "classes": dict(p["policy"]["classes"])}}
               for p in DECISION_PRESETS]
    return {"file": str(config.SETTINGS_FILE), "problem": why, "groups": groups, "engines": ENGINES,
            "local_running": active, "decision_presets": presets,
            "decision_preset": _active_decision_preset(raw)}


def check(s: dict[str, Any], v: Any) -> tuple[Any, str]:
    """The value as it is written, or why it can't be."""
    t, title = s["type"], s["title"]
    if t == "reset_schedule":
        return v, reset_schedule.validate(v, ENGINES)
    if t == "bool":
        if not isinstance(v, bool):
            return None, f"{title}: on or off"
        return v, ""
    if t in ("int", "number"):
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            try:
                v = float(str(v).strip())
            except ValueError:
                return None, f"{title}: a number"
        if not math.isfinite(v):
            return None, f"{title}: a finite number"
        if t == "int":
            if v != int(v):
                return None, f"{title}: a whole number"
            v = int(v)
        if s["key"] == "continuity.probe_minutes" and 0 < v < 30:
            return None, "Use 0 to disable retries or 30–60 minutes"
        if s["key"] == "compaction.claude_auto_compact_window" and 0 < v < compaction.MIN_CLAUDE_AUTO_COMPACT_WINDOW:
            return None, f"Use 0 to leave unset or at least {compaction.MIN_CLAUDE_AUTO_COMPACT_WINDOW} tokens"
        if v < s.get("min", 0) or ("max" in s and v > s["max"]):
            return None, f"{title}: from {s.get('min', 0)}" + (f" to {s['max']}" if "max" in s else " up")
        return v, ""
    if t == "choice":
        if v not in s["options"]:
            return None, f"{title}: one of " + ", ".join(map(str, s["options"]))
        return v, ""
    if t in ("mapping", "routes"):
        if not isinstance(v, dict) or len(v) > 100:
            return None, f"{title}: an object with at most 100 entries"
        if t == "routes" and any(k not in ENGINES or x not in ENGINES or k == x for k, x in v.items()):
            return None, "Review routes must name different engines"
        if t == "mapping" and any(not isinstance(k, str) or not re.fullmatch(r"[\w.-]+/[\w.-]+", k) or x not in ("direct", "trunk", "auto") for k, x in v.items()):
            return None, "Use owner/repo and direct, trunk or auto"
        return v, ""
    if t == "order":
        if not isinstance(v, list) or not v or not all(isinstance(x, str) for x in v):
            return None, f"{title}: a list of engines"
        seen: list[str] = []
        for x in v:
            if x not in s["options"]:
                return None, f"{title}: unknown engine {x}"
            if x not in seen:
                seen.append(x)
        return seen, ""
    if t == "model":
        v = " ".join(str(v or "").split())
        if len(v) > 120 or any(c in v for c in "\"'`;|&<>$\\"):
            return None, f"{title}: a model name (letters, digits, - . / :)"
        if v and s["key"].startswith(("models.", "review_tiers.claude")) and not (
                agents.claude_spelled(v) or v in ("opus", "sonnet", "haiku", "fable")):
            return None, f"{title}: a Claude model (opus, sonnet, haiku, opusplan or claude-...)"
        return v, ""
    if t == "text":
        v = " ".join(str(v or "").split())
        if s["key"] == "board_name" and v and v != config.repair_name(v):
            return None, "Use up to 48 letters, digits, dots, underscores or hyphens"
        if len(v) > 300:
            return None, f"{title}: at most 300 characters"
        return v, ""
    if t == "list":
        items = v if isinstance(v, list) else str(v or "").split(";")
        out = [" ".join(str(x).split()) for x in items if str(x).strip()]
        if len(out) > 20 or any(len(x) > 300 for x in out):
            return None, f"{title}: at most 20 entries of 300 characters"
        return out, ""
    return None, f"{title} can't be changed here"


def _write(raw: dict[str, Any]) -> None:
    path = config.SETTINGS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".board-settings.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(raw, indent=1, ensure_ascii=False) + "\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _apply_key(raw: dict[str, Any], s: dict[str, Any], value: Any, reset: bool = False) -> None:
    path = s["key"].split(".")
    if path[:2] == ["events", "levels"]:
        # a level alone in the file would replace all three (events.event_settings): the levels go in whole,
        # and a reset writes the default back instead of taking the level out
        if not isinstance(raw.get("events"), dict):
            raw["events"] = {}
        if not isinstance(raw["events"].get("levels"), dict) or not raw["events"]["levels"]:
            raw["events"]["levels"] = json.loads(json.dumps(config.DEFAULT_EVENTS["levels"]))
        if reset:
            reset, value = False, s["default"]
    d = raw
    for p in path[:-1]:
        if not isinstance(d.get(p), dict):
            if reset:
                return                               # nothing set there: the default is in force already
            d[p] = {}
        d = d[p]
    if reset:
        d.pop(path[-1], None)
    else:
        d[path[-1]] = value


def _sync_continuity_order(raw: dict[str, Any], primary: str) -> None:
    """Keep continuity.order aligned with Primary engine so failover never routes away from it."""
    if primary not in ENGINES:
        return
    cont = raw.get("continuity")
    if not isinstance(cont, dict):
        cont = {}
        raw["continuity"] = cont
    order = cont.get("order")
    if not isinstance(order, dict):
        order = {}
        cont["order"] = order
    raw_work = order.get("work")
    cur_work = raw_work if isinstance(raw_work, list) else ENGINES
    base_work = [e for e in cur_work if isinstance(e, str) and e in ENGINES and e != primary]
    if not base_work:
        base_work = [e for e in ENGINES if e != primary]
    order["work"] = [primary, *base_work]
    if engines.caps_of(primary).own_runs:
        for kind in ("orch", "decider", "review", "probe"):
            cur = order.get(kind)
            if isinstance(cur, list):
                rest = [e for e in cur if isinstance(e, str) and e in ENGINES and e != primary]
                order[kind] = [primary, *rest]


def _save_role(raw: dict[str, Any], setting: dict[str, Any], value: Any, reset: bool) -> str:
    """Serialize persistence and runtime replacement under _save_lock, outside store.lock."""
    section = raw.get("federation", {})
    if not isinstance(section, dict):
        return "invalid federation configuration"
    candidate = {**raw, "federation": dict(section)}
    _apply_key(candidate, setting, value, reset=reset)
    try:
        cfg = federation.load_config(candidate.get("federation", {}))
    except (TypeError, ValueError, AttributeError):
        return "invalid federation configuration"
    if cfg.runs_master and not cfg.peers:
        return "master requires a configured remote peer"
    if cfg.enabled and not 0 <= cfg.remote_port <= 65535:
        return "invalid federation port"
    current_runtime = federation.active_runtime()
    if current_runtime and current_runtime.cfg == cfg:
        _write(candidate)
        return ""
    _write(candidate)
    try:
        runtime = federation.restart()
        if cfg.enabled and runtime is None:
            raise RuntimeError("federation unavailable")
    except Exception:
        _write(raw)
        federation.restart()
        return "could not start federation"
    return ""


def save(key: Any, value: Any = None, reset: bool = False) -> str:
    """Change one setting (reset: back to its default). '' or why not."""
    s = by_key(str(key or ""))
    if not s:
        return "no such setting"
    if s.get("locked"):
        return f"{s['title']} is {s['locked']}"
    if s["key"].startswith("state:"):
        v = s["default"] if reset else value
        v, why = check(s, v)
        if why:
            return why
        with store.lock:
            if s["key"] == "state:rounds.on":
                rounds.set_rounds(on=v)
            else:
                rounds.set_rounds(every_min=v)
        store.save_and_push()
        return ""
    if not reset:
        value, why = check(s, value)
        if why:
            return why
    with _save_lock:
        raw, why = _read()                           # without a file of its own yet: the example, in force until now
        if why:
            return why
        if s["key"] == "federation.mode":
            return _save_role(raw, s, value, reset)
        _apply_key(raw, s, value, reset=reset)
        if s["key"] in ("continuity.yellow", "continuity.red"):
            limits = {item["key"]: current(raw, item)[0] for item in catalog()
                      if item["key"] in ("continuity.yellow", "continuity.red")}
            try:
                if not float(limits["continuity.yellow"]) < float(limits["continuity.red"]):
                    return "Yellow must be below Red"
            except (TypeError, ValueError):
                return "Quota thresholds must be numbers"
        if s["key"] in ("storage.warn_free_gb", "storage.critical_free_gb"):
            warn_item = by_key("storage.warn_free_gb")
            crit_item = by_key("storage.critical_free_gb")
            if warn_item and crit_item:
                w_val, _ = current(raw, warn_item)
                c_val, _ = current(raw, crit_item)
                if float(w_val) > 0 and float(c_val) > float(w_val):
                    return "Low-disk critical threshold (GB) must be less than or equal to warning threshold"
        if s["key"] in ("storage.warn_pct_max_free_gb", "storage.critical_pct_max_free_gb"):
            warn_item = by_key("storage.warn_pct_max_free_gb")
            crit_item = by_key("storage.critical_pct_max_free_gb")
            if warn_item and crit_item:
                w_val, _ = current(raw, warn_item)
                c_val, _ = current(raw, crit_item)
                if float(w_val) > 0 and float(c_val) > float(w_val):
                    return "Low-disk critical % ceiling (GB) must be less than or equal to warning % ceiling"
        if s["key"] == "agents":
            _sync_continuity_order(raw, str(s["default"] if reset else value))
        _write(raw)
    return ""


def apply_decision_preset(preset_id: Any) -> str:
    """Apply one of the three bulk Decisions presets across policy.json and board-settings.json.

    Every individual rule and granular setting remains editable afterwards. Returns '' or an error message.
    """
    pid = str(preset_id or "").strip().lower()
    preset = DECISION_PRESET_BY_ID.get(pid)
    if not preset:
        return "preset must be one of " + ", ".join(DECISION_PRESET_BY_ID)
    checked: list[tuple[dict[str, Any], Any]] = []
    for k, val in preset["settings"].items():
        s = by_key(k)
        if not s:
            return f"unknown setting in preset: {k}"
        v, why = check(s, val)
        if why:
            return why
        checked.append((s, v))
    with _save_lock:
        raw, why = _read()
        if why:
            return why
        p_why = policy.save({"preset": preset["policy"]["preset"], "classes": dict(preset["policy"]["classes"])})
        if p_why:
            return p_why
        for s, v in checked:
            _apply_key(raw, s, v)
        raw["decision_preset"] = pid
        _write(raw)
    return ""
