"""Experiment spec schema, strict YAML/JSON parser, validation rules and ledger writer."""
from __future__ import annotations

import json
import math
import pathlib
import re
import statistics
import time
from dataclasses import asdict, dataclass, field
from typing import Any

VERDICTS = ("confirmed", "refuted", "inconclusive", "invalid")
MODES = ("replay", "paired_tasks", "live_split", "dated_release")
STATUSES = ("proposed", "checked", "canary", "running", "stopped", "decided", "invalid")
_SAFE_ARM_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
BUDGET_KEYS = ("usd", "window_share", "gh_calls", "boards", "hours")
_ID_RE = re.compile(r"^[A-Z]{1,4}-\d{3,4}$")
DESIGNS = ("single_factor", "bundle")
_ID_PREFIX_RE = re.compile(r"^[A-Z]{1,4}$")


class SpecError(ValueError):
    """Raised when an experiment spec fails parsing or pre-run validation."""


@dataclass(frozen=True)
class ExperimentSpec:
    id: str
    title: str
    hypothesis: str
    factor: dict[str, Any]
    arms: dict[str, dict[str, Any]]
    workload: dict[str, Any]
    primary: str
    rule: str
    budget: dict[str, float]
    parent: str = "none"
    unit: str = "task pair"
    guardrails: list[str] = field(default_factory=list)
    sample: str = ""
    treatment_check: str = ""
    where: str = "local"
    status: str = "proposed"
    mode: str = "paired_tasks"
    base_sha: str = ""
    case_study: bool = False
    design: str = "single_factor"
    bundle_factors: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("raw", None)
        return data


@dataclass(frozen=True)
class ResultRecord:
    id: str
    verdict: str
    numbers: dict[str, Any]
    generations: dict[str, str]
    spent: dict[str, Any]
    invalid_runs: int = 0
    action: str = ""
    next: str = "none"
    reason: str = ""
    recorded_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "verdict": self.verdict,
            "numbers": self.numbers,
            "generations": self.generations,
            "spent": self.spent,
            "invalid_runs": self.invalid_runs,
            "action": self.action,
            "next": self.next,
            "reason": self.reason,
            "recorded_at": self.recorded_at,
        }


def _strip_comment(line: str) -> str:
    in_s = in_d = False
    esc = False
    for i, ch in enumerate(line):
        if esc:
            esc = False
            continue
        if ch == "\\":
            esc = True
            continue
        if ch == "'" and not in_d:
            in_s = not in_s
        elif ch == '"' and not in_s:
            in_d = not in_d
        elif ch == "#" and not in_s and not in_d:
            return line[:i].rstrip()
    return line.rstrip()


def _split_top_level(text: str, sep: str = ",") -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    depth = 0
    in_s = in_d = False
    esc = False
    for ch in text:
        if esc:
            cur.append(ch)
            esc = False
            continue
        if ch == "\\":
            cur.append(ch)
            esc = True
            continue
        if ch == "'" and not in_d:
            in_s = not in_s
        elif ch == '"' and not in_s:
            in_d = not in_d
        elif not in_s and not in_d:
            if ch in "{[":
                depth += 1
            elif ch in "}]":
                depth = max(0, depth - 1)
            elif ch == sep and depth == 0:
                parts.append("".join(cur).strip())
                cur = []
                continue
        cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts


def _unquote_key(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1]
    return s


def _parse_scalar(raw: str) -> Any:
    s = raw.strip()
    if not s:
        return ""
    if s.startswith("{") and s.endswith("}"):
        out: dict[str, Any] = {}
        inner = s[1:-1].strip()
        if not inner:
            return out
        for item in _split_top_level(inner):
            key, sep, val = item.partition(":")
            if not sep:
                raise SpecError(f"invalid inline mapping entry: {item!r}")
            out[_unquote_key(key)] = _parse_scalar(val)
        return out
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        return [_parse_scalar(x) for x in _split_top_level(inner)] if inner else []
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        return s[1:-1]
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "none", "~"):
        return None
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    if re.fullmatch(r"-?\d+\.\d+", s):
        return float(s)
    return s


def _parse_yaml_subset(text: str) -> dict[str, Any]:
    """Minimal zero-dependency YAML subset parser for experiment specs (mappings, lists, inline dicts/lists)."""
    lines: list[tuple[int, str]] = []
    for raw_line in text.splitlines():
        cleaned = _strip_comment(raw_line)
        if cleaned.strip():
            indent = len(cleaned) - len(cleaned.lstrip(" "))
            lines.append((indent, cleaned.strip()))
    root: dict[str, Any] = {}
    i = 0

    def parse_block(expected: int) -> Any:
        nonlocal i
        if i >= len(lines):
            return {}
        if lines[i][1].startswith("- "):
            arr: list[Any] = []
            while i < len(lines) and lines[i][0] == expected and lines[i][1].startswith("- "):
                item_text = lines[i][1][2:].strip()
                i += 1
                if not item_text:
                    if i < len(lines) and lines[i][0] > expected:
                        arr.append(parse_block(lines[i][0]))
                    else:
                        arr.append(None)
                else:
                    arr.append(_parse_scalar(item_text))
            return arr
        mapping: dict[str, Any] = {}
        while i < len(lines) and lines[i][0] == expected:
            content = lines[i][1]
            if content.startswith("- "):
                break
            key, sep, val = content.partition(":")
            if not sep:
                raise SpecError(f"invalid YAML line: {content!r}")
            k = _unquote_key(key)
            v = val.strip()
            i += 1
            if v:
                mapping[k] = _parse_scalar(v)
            elif i < len(lines) and lines[i][0] > expected:
                mapping[k] = parse_block(lines[i][0])
            else:
                mapping[k] = {}
        return mapping

    parsed = parse_block(lines[0][0]) if lines else root
    if not isinstance(parsed, dict):
        raise SpecError("experiment spec root must be a mapping")
    return parsed


_YAML12_BOOL_RE = re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$")
_YAML12_LOADER_CACHE: type[Any] | None = None


def _yaml12_loader(yaml_mod: Any) -> type[Any]:
    """Return a SafeLoader subclass using YAML 1.2 booleans and string-preserving mapping keys."""
    global _YAML12_LOADER_CACHE
    if _YAML12_LOADER_CACHE is not None:
        return _YAML12_LOADER_CACHE

    class _Yaml12SafeLoader(yaml_mod.SafeLoader):
        def construct_mapping(self, node: Any, deep: bool = False) -> dict[Any, Any]:
            if isinstance(node, yaml_mod.MappingNode):
                self.flatten_mapping(node)
                node.value = [
                    (
                        yaml_mod.ScalarNode("tag:yaml.org,2002:str", k.value, k.start_mark, k.end_mark, k.style)
                        if isinstance(k, yaml_mod.ScalarNode) and k.tag == "tag:yaml.org,2002:bool"
                        else k,
                        v,
                    )
                    for k, v in node.value
                ]
            return super().construct_mapping(node, deep=deep)

    _Yaml12SafeLoader.yaml_implicit_resolvers = {
        ch: [(tag, rx) for tag, rx in resolvers if tag != "tag:yaml.org,2002:bool"]
        for ch, resolvers in yaml_mod.SafeLoader.yaml_implicit_resolvers.items()
    }
    _Yaml12SafeLoader.add_implicit_resolver("tag:yaml.org,2002:bool", _YAML12_BOOL_RE, list("tTfF"))
    _YAML12_LOADER_CACHE = _Yaml12SafeLoader
    return _Yaml12SafeLoader


def parse_yaml_or_json(text: str) -> dict[str, Any]:
    """Parse JSON or YAML 1.2 (uses PyYAML SafeLoader when installed, else built-in strict YAML subset)."""
    stripped = text.strip()
    if stripped.startswith("{"):
        data = json.loads(stripped)
        if not isinstance(data, dict):
            raise SpecError("experiment spec root must be an object")
        return data
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError:
        return _parse_yaml_subset(text)
    loaded = yaml.load(text, Loader=_yaml12_loader(yaml))  # noqa: S506 - SafeLoader subclass with YAML 1.2 booleans
    if not isinstance(loaded, dict):
        raise SpecError("experiment spec root must be a mapping")
    return loaded


def _infer_mode(workload: dict[str, Any], explicit: str | None) -> str:
    if explicit:
        return explicit.strip().lower()
    if "replay" in workload:
        return "replay"
    if "split" in workload or "live" in workload:
        return "live_split"
    if "release_date" in workload:
        return "dated_release"
    return "paired_tasks"


def load_spec(path: pathlib.Path) -> ExperimentSpec:
    return spec_from_dict(parse_yaml_or_json(path.read_text(encoding="utf-8")))


def _bundle_list(value: Any) -> list[str]:
    return [str(x).strip() for x in value] if isinstance(value, list) else []


def spec_from_dict(raw: dict[str, Any]) -> ExperimentSpec:
    """Build an ExperimentSpec from an already parsed mapping (what load_spec reads from a file)."""
    workload_raw = raw.get("workload")
    workload: dict[str, Any] = dict(workload_raw) if isinstance(workload_raw, dict) else {}
    budget_raw = raw.get("budget")
    budget = (
        {k: float(v) for k, v in budget_raw.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
        if isinstance(budget_raw, dict)
        else {}
    )
    arms_raw = raw.get("arms")
    arms: dict[str, dict[str, Any]] = {}
    if isinstance(arms_raw, dict):
        for name, body in arms_raw.items():
            if not isinstance(body, dict):
                raise SpecError(f"arm {name!r} must be a mapping")
            arms[str(name)] = dict(body)
    factor_raw = raw.get("factor")
    factor: dict[str, Any] = dict(factor_raw) if isinstance(factor_raw, dict) else {}
    guardrails = raw.get("guardrails")
    g_list = [str(x) for x in guardrails] if isinstance(guardrails, list) else []
    bundle_factors = _bundle_list(raw.get("bundle_factors")) or _bundle_list(factor.get("bundle"))
    design_raw = str(raw.get("design") or "").strip().lower()
    design = design_raw or ("bundle" if isinstance(factor.get("bundle"), list) else "single_factor")
    spec = ExperimentSpec(
        id=str(raw.get("id") or "").strip(),
        title=str(raw.get("title") or "").strip(),
        hypothesis=str(raw.get("hypothesis") or "").strip(),
        factor=factor,
        arms=arms,
        workload=workload,
        primary=str(raw.get("primary") or "").strip(),
        rule=str(raw.get("rule") or "").strip(),
        budget=budget,
        parent=str(raw.get("parent") or "none").strip(),
        unit=str(raw.get("unit") or "task pair").strip(),
        guardrails=g_list,
        sample=str(raw.get("sample") or "").strip(),
        treatment_check=str(raw.get("treatment_check") or "").strip(),
        where=str(raw.get("where") or "local").strip(),
        status=str(raw.get("status") or "proposed").strip(),
        mode=_infer_mode(workload, str(raw.get("mode") or "")),
        base_sha=str(raw.get("base_sha") or "").strip(),
        case_study=bool(raw.get("case_study", False)) or ("case study" in str(raw.get("sample") or "").lower()),
        design=design,
        bundle_factors=bundle_factors,
        raw=raw,
    )
    return spec


def _production_names() -> list[str]:
    """Names the user's policy declares as production (policy key production_names)."""
    from .. import policy
    raw = policy.load().get("production_names")
    return [str(x).strip().lower() for x in raw if isinstance(x, str) and x.strip()] if isinstance(raw, list) else []


def _factor_key(factor: dict[str, Any]) -> str:
    if len(factor) == 1:
        val = next(iter(factor.values()))
        if isinstance(val, str) and val.strip():
            return val.strip()
        return str(next(iter(factor.keys())))
    return ""


def validate_spec(spec: ExperimentSpec, *, blocked_names: list[str] | None = None) -> list[str]:
    """Return a list of validation errors (empty when spec is runnable)."""
    errs: list[str] = []
    if not _ID_RE.match(spec.id):
        errs.append(f"invalid experiment id {spec.id!r} (expected e.g. E-002 or AA-001)")
    if not spec.title:
        errs.append("missing title")
    if not spec.hypothesis or len(spec.hypothesis.split()) < 5:
        errs.append("hypothesis must be a falsifiable prediction sentence")
    if spec.mode not in MODES:
        errs.append(f"invalid mode {spec.mode!r} (expected one of {MODES})")
    if spec.status not in STATUSES:
        errs.append(f"invalid status {spec.status!r} (expected one of {STATUSES})")
    is_aa = spec.id.startswith("AA-")
    if spec.design not in DESIGNS:
        errs.append(f"invalid design {spec.design!r} (expected one of {DESIGNS})")
    elif spec.design == "bundle":
        errs.extend(_validate_bundle(spec, is_aa))
    else:
        if spec.bundle_factors:
            errs.append("bundle_factors apply only to design 'bundle'")
        if len(spec.factor) != 1:
            errs.append("factor must declare exactly one switchable dimension")
    if len(spec.arms) < 2:
        errs.append("arms must define at least control and one variant")
    fkey = _factor_key(spec.factor) if spec.design == "single_factor" else ""
    if fkey and len(spec.arms) >= 2:
        non_factor_keys = {k for arm in spec.arms.values() for k in arm if k != fkey}
        arm_list = list(spec.arms.items())
        base_name, base_cfg = arm_list[0]
        for arm_name, arm_cfg in arm_list[1:]:
            for k in sorted(non_factor_keys):
                if arm_cfg.get(k) != base_cfg.get(k):
                    errs.append(f"arms {base_name!r} and {arm_name!r} differ outside factor {fkey!r}: key {k!r}")
        if not is_aa:
            distinct_vals = {json.dumps(cfg.get(fkey), sort_keys=True) for cfg in spec.arms.values()}
            if len(distinct_vals) < 2:
                errs.append(f"arms must vary factor {fkey!r} (use AA-* id for A/A sanity runs)")
    if not spec.workload:
        errs.append("workload must be non-empty")
    if not spec.primary:
        errs.append("missing primary metric")
    if not spec.rule:
        errs.append("missing decision rule")
    missing_caps = [k for k in BUDGET_KEYS if k not in spec.budget]
    if missing_caps:
        errs.append(f"budget missing required caps: {', '.join(missing_caps)}")
    for k, v in spec.budget.items():
        if not math.isfinite(v):
            errs.append(f"budget cap {k!r} must be a finite number (got {v!r})")
    for name in spec.arms:
        if not _SAFE_ARM_NAME.match(name) or ".." in name:
            errs.append(f"arm name {name!r} must use only letters, digits, '_', '.', '-' (it names a directory)")
    for k in BUDGET_KEYS:
        if k in spec.budget and spec.budget[k] < 0:
            errs.append(f"budget cap {k!r} cannot be negative")
    if "boards" in spec.budget and spec.budget["boards"] < 1:
        errs.append("budget cap 'boards' must be >= 1")
    if "hours" in spec.budget and spec.budget["hours"] <= 0:
        errs.append("budget cap 'hours' must be > 0")
    if "window_share" in spec.budget and spec.budget["window_share"] > 1.0:
        errs.append("budget cap 'window_share' must be <= 1.0")
    # Never allow customer/production repo names inside an experiment workload.
    blocked = [b.lower() for b in (blocked_names if blocked_names is not None else _production_names()) if b]
    blob = json.dumps({"workload": spec.workload, "arms": spec.arms, "title": spec.title}).lower()
    for name in blocked:
        if name and name in blob:
            errs.append(f"production/customer name {name!r} is forbidden in experiment workload")
    # Require explicit case_study marker if paired sample size is tiny (< 10 pairs) and not AA/replay.
    if spec.mode == "paired_tasks" and not is_aa and not spec.case_study:
        pairs_raw = spec.workload.get("pairs")
        tasks_n = spec.workload.get("task_count")
        repeats = spec.workload.get("repeats", 1)
        if isinstance(pairs_raw, int) and pairs_raw < 10:
            errs.append("paired_tasks sample < 10 pairs must be marked case_study: true")
        elif isinstance(tasks_n, int) and isinstance(repeats, int) and tasks_n * repeats < 10:
            errs.append("paired_tasks sample < 10 pairs must be marked case_study: true")
    return errs


def _validate_bundle(spec: ExperimentSpec, is_aa: bool) -> list[str]:
    """Swing-Big bundle rules: at least two declared factors, arms differ only on them, and at least one varies."""
    errs: list[str] = []
    factors = spec.bundle_factors
    if len(factors) < 2:
        errs.append("design 'bundle' needs at least two bundle_factors (else use a single_factor design)")
    if any(not f for f in factors) or len(set(factors)) != len(factors):
        errs.append("bundle_factors must be distinct non-empty names")
    declared = spec.factor.get("bundle")
    if spec.factor and (set(spec.factor) != {"bundle"} or not isinstance(declared, list)):
        errs.append("a bundle design's factor must be empty or {bundle: [...]} listing the bundle_factors")
    elif isinstance(declared, list) and sorted(str(x).strip() for x in declared) != sorted(factors):
        errs.append("factor.bundle and bundle_factors name different factors")
    if len(spec.arms) < 2 or not factors:
        return errs
    bundled = set(factors)
    arm_list = list(spec.arms.items())
    base_name, base_cfg = arm_list[0]
    other_keys = {k for arm in spec.arms.values() for k in arm if k not in bundled}
    for arm_name, arm_cfg in arm_list[1:]:
        for k in sorted(other_keys):
            if arm_cfg.get(k) != base_cfg.get(k):
                errs.append(f"arms {base_name!r} and {arm_name!r} differ outside bundle {sorted(bundled)}: key {k!r}")
    if not is_aa:
        varies = any(
            len({json.dumps(cfg.get(k), sort_keys=True) for cfg in spec.arms.values()}) >= 2 for k in factors
        )
        if not varies:
            errs.append(f"arms must vary at least one bundled factor of {factors} (use AA-* id for A/A sanity runs)")
    return errs


def _arm_suffix(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("_.-") or "factor"


def generate_ablation_specs(
    spec: ExperimentSpec, *, winner_arm: str, baseline_arm: str = "", id_prefix: str = "A"
) -> list[dict[str, Any]]:
    """Single-factor follow-up specs for a bundle: each reverts one differing factor of the winner to the baseline.

    The result of a Swing-Big bundle says only that the bundle as a whole won; these specs isolate which factor did it.
    Each dict is a complete spec (it passes validate_spec(spec_from_dict(d))) with arms {winner, ablate_<factor>}.
    """
    if spec.design != "bundle" or not spec.bundle_factors:
        raise SpecError("ablation specs need a design 'bundle' spec with bundle_factors")
    if not _ID_PREFIX_RE.match(id_prefix):
        raise SpecError(f"ablation id prefix {id_prefix!r} must be 1-4 capital letters")
    if winner_arm not in spec.arms:
        raise SpecError(f"unknown winner arm {winner_arm!r} (arms: {list(spec.arms)})")
    if not baseline_arm:
        baseline_arm = next((a for a in spec.arms if a != winner_arm), "")
    if baseline_arm not in spec.arms or baseline_arm == winner_arm:
        raise SpecError(f"baseline arm {baseline_arm!r} must be another arm of {list(spec.arms)}")
    win_cfg, base_cfg = spec.arms[winner_arm], spec.arms[baseline_arm]
    out: list[dict[str, Any]] = []
    for k in spec.bundle_factors:
        if win_cfg.get(k) == base_cfg.get(k):
            continue
        ablated = {key: val for key, val in win_cfg.items() if key != k}
        if k in base_cfg:
            ablated[k] = base_cfg[k]
        n = len(out) + 1
        arm_name = f"ablate_{_arm_suffix(k)}"[:64]
        out.append({
            "id": f"{id_prefix}-{n:03d}",
            "title": f"Ablate {k} from {spec.id} winner {winner_arm}",
            "hypothesis": (
                f"Reverting only {k} of arm {winner_arm} to the {baseline_arm} value changes "
                f"{spec.primary or 'the primary metric'} measurably."
            ),
            "parent": spec.id,
            "design": "single_factor",
            "ablates": k,
            "factor": {"setting": k},
            "arms": {winner_arm: dict(win_cfg), arm_name: ablated},
            "workload": json.loads(json.dumps(spec.workload)),
            "primary": spec.primary,
            "rule": spec.rule,
            "budget": dict(spec.budget),
            "guardrails": list(spec.guardrails),
            "unit": spec.unit,
            "sample": spec.sample,
            "where": spec.where,
            "mode": spec.mode,
            "case_study": spec.case_study,
            "status": "proposed",
        })
    return out


def _mean(values: list[float]) -> float:
    return round(sum(values) / len(values), 4) if values else 0.0


def compute_arm_summary(task_results: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate one arm's per-task results into its comparison numbers (pass rate, turns, latency, cost, tokens)."""
    def num(row: dict[str, Any], key: str) -> float:
        v = row.get(key)
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else 0.0

    total = len(task_results)
    passed = sum(1 for r in task_results if r.get("passed"))
    latencies = [num(r, "latency_s") for r in task_results if isinstance(r.get("latency_s"), (int, float))]
    cost = round(sum(num(r, "cost_usd") for r in task_results), 6)
    return {
        "tasks_total": total,
        "tasks_passed": passed,
        "pass_rate": round(passed / total, 4) if total else 0.0,
        "mean_turns": _mean([num(r, "turns") for r in task_results]),
        "mean_decisions_per_thread": _mean([num(r, "decisions") for r in task_results]),
        "median_latency_s": round(statistics.median(latencies), 4) if latencies else 0.0,
        "mean_latency_s": _mean(latencies),
        "total_cost_usd": cost,
        "cost_per_pass_usd": round(cost / passed, 6) if passed else None,
        "tokens_total": int(sum(num(r, "tokens") for r in task_results)),
    }


def append_event(ledger_path: pathlib.Path, event: dict[str, Any]) -> None:
    """Append one JSONL state-change record to data/experiments.jsonl."""
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    row = {"at": time.time(), **event}
    with ledger_path.open("a", encoding="utf-8") as out:
        out.write(json.dumps(row, sort_keys=True) + "\n")


def write_result(exp_dir: pathlib.Path, result: ResultRecord) -> pathlib.Path:
    """Write aggregate result record to docs/experiments/<id>/result.yaml (JSON-subset YAML, no raw logs)."""
    if result.verdict not in VERDICTS:
        raise SpecError(f"invalid verdict {result.verdict!r} (expected one of {VERDICTS})")
    exp_dir.mkdir(parents=True, exist_ok=True)
    out_path = exp_dir / "result.yaml"
    data = result.to_dict()
    try:
        import yaml  # type: ignore[import-untyped]
        text = yaml.safe_dump(data, sort_keys=False)
    except ImportError:
        text = json.dumps(data, indent=2) + "\n"
    out_path.write_text(text, encoding="utf-8")
    return out_path
