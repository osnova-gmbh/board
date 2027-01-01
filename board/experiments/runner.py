"""Unified replay and paired task-set experiment runner (E-001, E-002, E-004, AA-001).

Verdicts are pure arithmetic on the rule declared in the spec — never an LLM interpretation.
"""
from __future__ import annotations

import json
import math
import os
import pathlib
import random
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any

from .. import compaction, generations, usage
from .budget import BudgetCaps, BudgetSnapshot, check_stop_rules, collect_spend_from_usage, count_gh_calls
from .preflight import PreflightAbortController, Turn1Expectation, Turn1Receipt, expectation_for_arm
from .spec import (
    ExperimentSpec,
    ResultRecord,
    SpecError,
    append_event,
    compute_arm_summary,
    generate_ablation_specs,
    validate_spec,
    write_result,
)

if TYPE_CHECKING:
    from .adapters import ExperimentDispatchAdapter

_OPUS_WIN_REJECT_RE = re.compile(r"reject\s+if\s+\w+\s+wins\s+(\d+)\s+or\s+more\s+of\s+(\d+)", re.I)
_COST_RATIO_RE = re.compile(r"cost\s+ratio\s*<=\s*([0-9.]+)", re.I)


def exact_sign_test_p(wins: int, losses: int) -> float:
    """One-sided exact binomial sign test P[Binomial(wins + losses, 0.5) >= wins]."""
    n = wins + losses
    if n <= 0:
        return 1.0
    total = sum(math.comb(n, k) for k in range(wins, n + 1))
    return total / (2**n)


def collect_compaction_summary(data_dirs: Iterable[pathlib.Path]) -> dict[str, Any]:
    """Aggregate compaction telemetry across arm ledgers via board.usage and board.compaction (E-004)."""
    dirs = [pathlib.Path(d) for d in data_dirs]
    if len(dirs) == 1:
        return usage.compaction_summary(dirs[0] / "usage.jsonl")
    all_events: list[dict[str, Any]] = []
    all_runs: list[dict[str, Any]] = []
    for data_dir in dirs:
        ledger = data_dir / "usage.jsonl"
        if not ledger.is_file():
            continue
        all_events.extend(usage.compaction_events(ledger))
        runs, _ = usage.load(ledger)
        all_runs.extend(runs.values())
    return compaction.summarize_events(all_events, all_runs)


def evaluate_paired_rule(
    rule: str,
    *,
    control_wins: int,
    variant_wins: int,
    ties: int,
    control_cost: float,
    variant_cost: float,
    min_pairs: int = 0,
) -> tuple[str, dict[str, Any]]:
    """Apply the written paired comparison rule arithmetically and return (verdict, stats).

    A rule that names its sample ("... of 30 pairs") or a caller-supplied min_pairs can only confirm once that many
    pairs were scored; a smaller sample is inconclusive however good it looks.
    """
    pairs = control_wins + variant_wins + ties
    cost_ratio = round(variant_cost / control_cost, 4) if control_cost > 0 else 1.0
    p_val = round(exact_sign_test_p(control_wins, variant_wins), 6)
    nums: dict[str, Any] = {
        "pairs": pairs,
        "control_wins": control_wins,
        "variant_wins": variant_wins,
        "ties": ties,
        "control_cost_usd": round(control_cost, 4),
        "variant_cost_usd": round(variant_cost, 4),
        "cost_ratio": cost_ratio,
        "sign_test_p_control_better": p_val,
    }
    m_rej = _OPUS_WIN_REJECT_RE.search(rule)
    m_cost = _COST_RATIO_RE.search(rule)
    required = max(int(min_pairs), int(m_rej.group(2)) if m_rej else 0)
    nums["required_pairs"] = required
    if m_rej:
        rej_wins = int(m_rej.group(1))
        if control_wins >= rej_wins:
            return ("refuted", nums)
        if m_cost and cost_ratio <= float(m_cost.group(1)) and pairs > 0 and pairs >= required:
            return ("confirmed", nums)
        return ("inconclusive", nums)
    if pairs > 0 and p_val <= 0.05 and control_wins > variant_wins:
        return ("refuted", nums)
    if pairs > 0 and pairs >= required and exact_sign_test_p(variant_wins, control_wins) <= 0.05:
        return ("confirmed", nums)
    return ("inconclusive", nums)


def build_paired_schedule(tasks: list[dict[str, Any]], arms: list[str], *, repeats: int = 1, seed: int = 0) -> list[dict[str, Any]]:
    """Build reproducible interleaved task-pair schedule with randomized within-pair arm order."""
    rng = random.Random(seed)  # noqa: S311 - deterministic experiment randomization, not crypto
    schedule: list[dict[str, Any]] = []
    for rep in range(repeats):
        for task in tasks:
            order = list(arms)
            rng.shuffle(order)
            for arm in order:
                schedule.append({"task": task, "arm": arm, "repeat": rep, "pair_id": f"{task['id']}-r{rep}"})
    return schedule


def run_replay(
    spec: ExperimentSpec,
    *,
    repo_root: pathlib.Path,
    ledger_path: pathlib.Path,
    exp_dir: pathlib.Path | None = None,
    timeout_s: float = 600.0,
) -> ResultRecord:
    """Wrap an existing tests/*_on_history.py or *_replay.py script behind the uniform ResultRecord."""
    errs = validate_spec(spec)
    if errs:
        res = ResultRecord(id=spec.id, verdict="invalid", numbers={}, generations={}, spent={}, reason="; ".join(errs))
        append_event(ledger_path, {"id": spec.id, "status": "invalid", "verdict": "invalid", "reason": res.reason})
        return res
    script_rel = str(spec.workload.get("replay") or "").strip()
    script_path = (repo_root / script_rel).resolve() if script_rel else repo_root
    if script_rel and not script_path.is_relative_to(repo_root.resolve()):
        res = ResultRecord(
            id=spec.id,
            verdict="invalid",
            numbers={},
            generations={},
            spent={},
            reason=f"replay script escapes the repository: {script_rel}",
        )
        append_event(ledger_path, {"id": spec.id, "status": "invalid", "verdict": "invalid", "reason": res.reason})
        return res
    if not script_rel or not script_path.is_file():
        res = ResultRecord(
            id=spec.id,
            verdict="invalid",
            numbers={},
            generations={},
            spent={},
            reason=f"replay script not found: {script_rel}",
        )
        append_event(ledger_path, {"id": spec.id, "status": "invalid", "verdict": "invalid", "reason": res.reason})
        return res
    extra_args = [str(a) for a in (spec.workload.get("args") or [])]
    append_event(ledger_path, {"id": spec.id, "status": "running", "mode": "replay", "script": script_rel})
    t0 = time.monotonic()
    done = subprocess.run(
        [sys.executable, "-I", str(script_path), *extra_args],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
    )
    elapsed_h = (time.monotonic() - t0) / 3600.0
    parsed: dict[str, Any] = {"exit_code": done.returncode}
    for line in reversed((done.stdout or "").splitlines()):
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    parsed.update(obj)
                    break
            except ValueError:
                continue
    verdict = "inconclusive" if done.returncode == 0 else "invalid"
    if isinstance(parsed.get("verdict"), str) and parsed["verdict"] in ("confirmed", "refuted", "inconclusive", "invalid"):
        verdict = parsed["verdict"]
    gen_id = generations.current()
    res = ResultRecord(
        id=spec.id,
        verdict=verdict,
        numbers=parsed,
        generations={"replay": gen_id},
        spent={"usd": 0.0, "window_share": 0.0, "gh_calls": 0, "hours": round(elapsed_h, 4)},
        reason="" if done.returncode == 0 else f"replay exited {done.returncode}: {(done.stderr or '').strip()[:240]}",
    )
    append_event(ledger_path, {"id": spec.id, "status": "decided", "verdict": res.verdict, "numbers": res.numbers})
    if exp_dir is not None:
        write_result(exp_dir, res)
    return res


TaskExecutor = Callable[[dict[str, Any], str, dict[str, Any]], dict[str, Any]]
ProbeFn = Callable[[str, dict[str, Any], Turn1Expectation], Turn1Receipt]


_FIXTURE_ENGINE = "fixture-agent"


def _env_fixture_mode() -> bool:
    return os.environ.get("BOARD_FIXTURE_AGENT", "").strip().lower() in ("1", "true", "yes", "on")


def _arm_is_fixture(arm_cfg: dict[str, Any]) -> bool:
    if str(arm_cfg.get("agents") or "").strip().lower() == _FIXTURE_ENGINE:
        return True
    if str(arm_cfg.get("engine") or "").strip().lower() == _FIXTURE_ENGINE:
        return True
    fx = arm_cfg.get("fixture_agent")
    return isinstance(fx, dict) and bool(fx.get("enabled"))


def _fixture_arm_conflict(arm_cfg: dict[str, Any], label: str) -> str:
    """Why a fixture arm's own settings could still reach a real engine, or ''."""
    for key in ("engine", "agents"):
        val = str(arm_cfg.get(key) or "").strip().lower()
        if val and val != _FIXTURE_ENGINE:
            return f"fixture-only execution refuses {label} with {key} {val!r}"
    fx = arm_cfg.get("fixture_agent")
    if isinstance(fx, dict) and any(str(fx.get(k) or "").strip() for k in ("cmd", "command")):
        return f"fixture-only execution refuses {label} with a fixture_agent command override"
    if arm_cfg.get("cloud"):
        return f"fixture-only execution refuses {label} with cloud=True"
    return ""


def _non_fixture_brief_reason(obj: dict[str, Any], label: str) -> str:
    sources: list[dict[str, Any]] = [obj]
    nested = obj.get("brief")
    if isinstance(nested, dict):
        sources.append(nested)
    for src in sources:
        eng = str(src.get("engine") or "").strip().lower()
        if eng and eng != _FIXTURE_ENGINE:
            return f"fixture-only execution refuses {label} with engine {eng!r}"
        if src.get("cloud"):
            return f"fixture-only execution refuses {label} with cloud=True"
    return ""


def run_paired_tasks(
    spec: ExperimentSpec,
    tasks: list[dict[str, Any]],
    *,
    executor: TaskExecutor,
    probe: ProbeFn,
    ledger_path: pathlib.Path,
    evidence_dir: pathlib.Path,
    exp_dir: pathlib.Path | None = None,
    arm_generations: dict[str, dict[str, Any]] | None = None,
    arm_data_dirs: list[pathlib.Path] | None = None,
    gh_logs: list[pathlib.Path] | None = None,
    window_share_fn: Callable[[], float] | None = None,
    expect_for_arm: Callable[[str, dict[str, Any]], Turn1Expectation] | None = None,
    seed: int = 0,
    fixture_only: bool | None = None,
) -> ResultRecord:
    """Execute a paired task-set experiment with budget pre-check, probe gate, 5-cap budget stops and arithmetic verdict."""
    errs = validate_spec(spec)
    if errs:
        res = ResultRecord(id=spec.id, verdict="invalid", numbers={}, generations={}, spent={}, reason="; ".join(errs))
        append_event(ledger_path, {"id": spec.id, "status": "invalid", "verdict": "invalid", "reason": res.reason})
        return res

    arm_names = list(spec.arms.keys())
    control_arm, variant_arm = arm_names[0], arm_names[1]
    caps = BudgetCaps.from_dict(spec.budget)
    abort = PreflightAbortController(spec.id, evidence_dir)
    t0 = time.monotonic()
    repeats = int(spec.workload.get("repeats") or 1)
    expected_pairs = len(tasks) * repeats

    # Verify non-factor fingerprint equality between arms when provided.
    drifted: list[str] = []
    gen_ids: dict[str, str] = {}
    if arm_generations:
        for name, fp in arm_generations.items():
            gen_ids[name] = str(fp.get("gen") or "")
        if not spec.id.startswith("AA-") and len(spec.arms) >= 2:
            ignore = {"settings_hash", "knobs"} if spec.factor.get("setting") else set()
            ignore |= {"knobs"} if spec.factor.get("env") else set()
            drifted = generations.compare_parts(arm_generations[control_arm], arm_generations[variant_arm], ignore=ignore)
        elif spec.id.startswith("AA-"):
            drifted = generations.compare_parts(arm_generations[control_arm], arm_generations[variant_arm])

    spent_usd = 0.0
    lost_runs = 0
    total_runs = 0
    real_runs = 0

    def _current_spent() -> dict[str, Any]:
        return {
            "usd": round(max(spent_usd, collect_spend_from_usage(arm_data_dirs or [])), 4),
            "window_share": window_share_fn() if window_share_fn else 0.0,
            "gh_calls": count_gh_calls(gh_logs or []),
            "hours": round((time.monotonic() - t0) / 3600.0, 4),
        }

    def _stop_hit() -> tuple[str, str] | None:
        snap = BudgetSnapshot(
            usd=max(spent_usd, collect_spend_from_usage(arm_data_dirs or [])),
            window_share=window_share_fn() if window_share_fn else 0.0,
            gh_calls=count_gh_calls(gh_logs or []),
            boards=len(arm_names),
            real_runs=real_runs,
            hours=(time.monotonic() - t0) / 3600.0,
            lost_runs=lost_runs,
            total_runs=total_runs,
        )
        return check_stop_rules(caps, snap)

    # Check budget caps BEFORE running any canary probes so an already-capped run spends zero calls.
    pre_hit = _stop_hit()
    if pre_hit is not None:
        pre_verdict, pre_reason = pre_hit
        verdict = "invalid" if pre_verdict == "invalid" else "inconclusive"
        status = "stopped" if pre_verdict == "stopped" else "invalid"
        res = ResultRecord(
            id=spec.id,
            verdict=verdict,
            numbers={"tasks_started": 0, "pairs": 0, "expected_pairs": expected_pairs},
            generations=gen_ids,
            spent=_current_spent(),
            reason=pre_reason,
        )
        append_event(ledger_path, {"id": spec.id, "status": status, "verdict": res.verdict, "numbers": res.numbers, "reason": res.reason})
        if exp_dir is not None:
            write_result(exp_dir, res)
        return res

    # Enforce fixture-only execution when running under BOARD_FIXTURE_AGENT=1, a $0 USD cap, or fixture arm config.
    global_fixture = (caps.usd <= 0.0) or (_env_fixture_mode() if fixture_only is None else bool(fixture_only))
    fixture_violation = ""
    any_fixture_arm = global_fixture or any(_arm_is_fixture(cfg) for cfg in spec.arms.values())
    if global_fixture:
        fixture_violation = _non_fixture_brief_reason(spec.workload, "workload")
        if not fixture_violation:
            for arm_name, arm_cfg in spec.arms.items():
                fixture_violation = _non_fixture_brief_reason(arm_cfg, f"arm {arm_name!r}")
                if fixture_violation:
                    break
    if not fixture_violation and any_fixture_arm:
        # Each fixture arm's own engine settings, the shared workload and the inherited environment must not reach a
        # real engine either (a fixture flag next to engine: claude, or a fixture command override).
        for arm_name, arm_cfg in spec.arms.items():
            if global_fixture or _arm_is_fixture(arm_cfg):
                fixture_violation = _fixture_arm_conflict(arm_cfg, f"fixture arm {arm_name!r}")
                if fixture_violation:
                    break
        if not fixture_violation:
            fixture_violation = _non_fixture_brief_reason(spec.workload, "workload of a fixture arm")
        if not fixture_violation and os.environ.get("BOARD_FIXTURE_AGENT_CMD", "").strip():
            fixture_violation = "fixture-only execution refuses an inherited BOARD_FIXTURE_AGENT_CMD override"
    if not fixture_violation:
        for arm_name, arm_cfg in spec.arms.items():
            if global_fixture or _arm_is_fixture(arm_cfg):
                for task in tasks:
                    fixture_violation = _non_fixture_brief_reason(
                        task, f"task {task.get('id', '')!r} on fixture arm {arm_name!r}"
                    )
                    if fixture_violation:
                        break
            if fixture_violation:
                break
    if fixture_violation:
        res = ResultRecord(
            id=spec.id,
            verdict="invalid",
            numbers={"tasks_started": 0},
            generations=gen_ids,
            spent=_current_spent(),
            reason=fixture_violation,
        )
        append_event(ledger_path, {"id": spec.id, "status": "invalid", "verdict": "invalid", "reason": res.reason})
        if exp_dir is not None:
            write_result(exp_dir, res)
        return res

    append_event(ledger_path, {"id": spec.id, "status": "canary", "arms": arm_names})

    # Probe every arm BEFORE scheduling any task work.
    for arm_name in arm_names:
        expect = (
            expect_for_arm(arm_name, spec.arms[arm_name])
            if expect_for_arm
            else expectation_for_arm(spec.arms[arm_name])
        )
        receipt = probe(arm_name, spec.arms[arm_name], expect)
        if not abort.record_receipt(arm_name, "canary", receipt):
            res = ResultRecord(
                id=spec.id,
                verdict="invalid",
                numbers={"tasks_started": 0},
                generations=gen_ids,
                spent=_current_spent(),
                reason=f"canary failed: {abort.reason}",
            )
            append_event(ledger_path, {"id": spec.id, "status": "invalid", "verdict": "invalid", "reason": res.reason})
            if exp_dir is not None:
                write_result(exp_dir, res)
            return res

    if drifted:
        res = ResultRecord(
            id=spec.id,
            verdict="invalid",
            numbers={"tasks_started": 0, "drifted": drifted},
            generations=gen_ids,
            spent=_current_spent(),
            reason=f"non-factor fingerprint drift: {', '.join(drifted)}",
        )
        append_event(ledger_path, {"id": spec.id, "status": "invalid", "verdict": "invalid", "reason": res.reason})
        if exp_dir is not None:
            write_result(exp_dir, res)
        return res

    schedule = build_paired_schedule(tasks, arm_names, repeats=repeats, seed=seed)
    append_event(ledger_path, {"id": spec.id, "status": "running", "scheduled": len(schedule)})

    outcomes: dict[str, dict[str, dict[str, Any]]] = {}
    stop_verdict = ""
    stop_reason = ""

    for slot in schedule:
        if not abort.can_dispatch():
            stop_verdict, stop_reason = "invalid", abort.reason
            break
        hit = _stop_hit()
        if hit is not None:
            stop_verdict, stop_reason = hit
            break

        task = slot["task"]
        arm_name = slot["arm"]
        result = executor(task, arm_name, spec.arms[arm_name])
        total_runs += 1
        spent_usd += float(result.get("cost_usd") or 0.0)
        if result.get("lost"):
            lost_runs += 1
        if result.get("real_run"):
            real_runs += 1
        if global_fixture or _arm_is_fixture(spec.arms[arm_name]):
            res_eng = str(result.get("engine") or "").strip().lower()
            if result.get("real_run") or (res_eng and res_eng != _FIXTURE_ENGINE):
                stop_verdict = "invalid"
                stop_reason = f"fixture-only arm {arm_name!r} executed non-fixture run ({res_eng or 'real_run'})"
                break
        t1_receipt = result.get("turn1_receipt")
        if isinstance(t1_receipt, Turn1Receipt) and not abort.record_receipt(arm_name, str(task["id"]), t1_receipt):
            stop_verdict, stop_reason = "invalid", abort.reason
            break
        outcomes.setdefault(slot["pair_id"], {})[arm_name] = result
        # Re-check after every slot, the last one included: a final-slot overrun or lost-run spike must not slip by.
        hit = _stop_hit()
        if hit is not None:
            stop_verdict, stop_reason = hit
            break

    # Compute pair-level arithmetic verdict (unless aborted invalid before scoring).
    elapsed_h = round((time.monotonic() - t0) / 3600.0, 4)
    if stop_verdict == "invalid":
        res = ResultRecord(
            id=spec.id,
            verdict="invalid",
            numbers={"tasks_started": total_runs},
            generations=gen_ids,
            spent={
                "usd": round(max(spent_usd, collect_spend_from_usage(arm_data_dirs or [])), 4),
                "window_share": window_share_fn() if window_share_fn else 0.0,
                "gh_calls": count_gh_calls(gh_logs or []),
                "hours": elapsed_h,
            },
            invalid_runs=lost_runs,
            reason=stop_reason,
        )
    else:
        c_wins = v_wins = ties = 0
        c_cost = v_cost = 0.0
        for pair in outcomes.values():
            if control_arm not in pair or variant_arm not in pair:
                continue
            cr, vr = pair[control_arm], pair[variant_arm]
            c_ok, v_ok = bool(cr.get("passed")), bool(vr.get("passed"))
            c_cost += float(cr.get("cost_usd") or 0.0)
            v_cost += float(vr.get("cost_usd") or 0.0)
            if c_ok and not v_ok:
                c_wins += 1
            elif v_ok and not c_ok:
                v_wins += 1
            else:
                ties += 1
        verdict, nums = evaluate_paired_rule(
            spec.rule,
            control_wins=c_wins,
            variant_wins=v_wins,
            ties=ties,
            control_cost=c_cost,
            variant_cost=v_cost,
            min_pairs=expected_pairs,
        )
        nums["tasks_started"] = total_runs
        nums["expected_pairs"] = expected_pairs
        if arm_data_dirs and (
            spec.factor.get("setting") == "compaction" or any("compaction" in cfg for cfg in spec.arms.values())
        ):
            nums["compaction"] = collect_compaction_summary(arm_data_dirs)
        if spec.id.startswith("AA-"):
            # A/A sanity pass: requires at least one completed pair, no early stop, and no large gap.
            pairs = c_wins + v_wins + ties
            if (stop_verdict == "stopped" and pairs < expected_pairs) or pairs == 0:
                verdict = "inconclusive"
            else:
                verdict = "confirmed" if abs(c_wins - v_wins) <= max(2, int(0.4 * pairs)) else "invalid"
        elif stop_verdict == "stopped" and (c_wins + v_wins + ties) < expected_pairs:
            # Stopped before the planned sample was scored: whatever the partial numbers say, it is not a verdict.
            verdict = "inconclusive"
        res = ResultRecord(
            id=spec.id,
            verdict=verdict,
            numbers=nums,
            generations=gen_ids,
            spent={
                "usd": round(max(spent_usd, collect_spend_from_usage(arm_data_dirs or [])), 4),
                "window_share": window_share_fn() if window_share_fn else 0.0,
                "gh_calls": count_gh_calls(gh_logs or []),
                "hours": elapsed_h,
            },
            invalid_runs=lost_runs,
            reason=stop_reason,
        )
    status = "stopped" if stop_verdict == "stopped" else ("invalid" if res.verdict == "invalid" else "decided")
    append_event(ledger_path, {"id": spec.id, "status": status, "verdict": res.verdict, "numbers": res.numbers, "reason": res.reason})
    if exp_dir is not None:
        write_result(exp_dir, res)
    return res


def _pick_ablation_arms(arm_names: list[str], summaries: dict[str, dict[str, Any]]) -> tuple[str, str]:
    """(winner, baseline) for a bundle: the higher pass rate wins, then the lower cost; a tie goes to the variant."""
    control, variant = arm_names[0], arm_names[1]
    c, v = summaries.get(control, {}), summaries.get(variant, {})
    if (c.get("pass_rate", 0.0), -float(c.get("total_cost_usd") or 0.0)) > (
        v.get("pass_rate", 0.0), -float(v.get("total_cost_usd") or 0.0)
    ):
        return control, variant
    return variant, control


def run_dag_experiment(
    spec: ExperimentSpec,
    tasks: list[dict[str, Any]],
    *,
    adapter: ExperimentDispatchAdapter,
    ledger_path: pathlib.Path,
    exp_dir: pathlib.Path | None = None,
    dry_run: bool = False,
    seed: int = 0,
    timeout_s: float = 600.0,
    fixture_only: bool | None = None,
) -> ResultRecord:
    """Run every arm of a paired task set as a DAG through a dispatch adapter and score it arithmetically.

    Budget caps are checked before any dispatch and again after each arm; a bundle (Swing-Big) design also emits the
    single-factor ablation specs that isolate which bundled factor made the difference. Arms run in a seeded order.
    """
    def finish(res: ResultRecord, status: str) -> ResultRecord:
        append_event(ledger_path, {"id": spec.id, "status": status, "verdict": res.verdict, "numbers": res.numbers,
                                   "reason": res.reason})
        if exp_dir is not None:
            write_result(exp_dir, res)
        return res

    errs = validate_spec(spec)
    if errs:
        res = ResultRecord(id=spec.id, verdict="invalid", numbers={}, generations={}, spent={}, reason="; ".join(errs))
        append_event(ledger_path, {"id": spec.id, "status": "invalid", "verdict": "invalid", "reason": res.reason})
        return res
    arm_names = list(spec.arms)
    caps = BudgetCaps.from_dict(spec.budget)
    t0 = time.monotonic()
    spent_usd = 0.0
    real_runs = lost_runs = total_runs = 0
    adapter_name = str(getattr(adapter, "adapter_name", type(adapter).__name__))

    def spent() -> dict[str, Any]:
        return {"usd": round(spent_usd, 6), "window_share": 0.0, "gh_calls": 0,
                "hours": round((time.monotonic() - t0) / 3600.0, 6)}

    def stop_hit() -> tuple[str, str] | None:
        return check_stop_rules(caps, BudgetSnapshot(
            usd=spent_usd, boards=len(arm_names), real_runs=real_runs, hours=(time.monotonic() - t0) / 3600.0,
            lost_runs=lost_runs, total_runs=total_runs,
        ))

    global_fixture = (caps.usd <= 0.0) or (_env_fixture_mode() if fixture_only is None else bool(fixture_only))
    violation = ""
    for arm_name, arm_cfg in spec.arms.items():
        if global_fixture or _arm_is_fixture(arm_cfg):
            violation = _fixture_arm_conflict(arm_cfg, f"fixture arm {arm_name!r}") or next(
                (why for t in tasks if (why := _non_fixture_brief_reason(t, f"task {t.get('id', '')!r}"))), "")
            if violation:
                break
    if violation:
        return finish(ResultRecord(id=spec.id, verdict="invalid", numbers={"tasks_started": 0}, generations={},
                                   spent=spent(), reason=violation), "invalid")

    pre = stop_hit()
    if pre is not None and not dry_run:
        verdict = "invalid" if pre[0] == "invalid" else "inconclusive"
        return finish(ResultRecord(id=spec.id, verdict=verdict, numbers={"tasks_started": 0, "arms": {}},
                                   generations={}, spent=spent(), reason=pre[1]),
                      "stopped" if pre[0] == "stopped" else "invalid")

    order = list(arm_names)
    random.Random(seed).shuffle(order)  # noqa: S311 - deterministic experiment randomization, not crypto
    append_event(ledger_path, {"id": spec.id, "status": "running", "mode": "dag", "adapter": adapter_name,
                               "arms": order, "dry_run": dry_run})
    dags: dict[str, dict[str, Any]] = {}
    receipts: dict[str, dict[str, Any]] = {}
    arm_results: dict[str, list[dict[str, Any]]] = {}
    stop_verdict = stop_reason = ""
    for arm_name in order:
        try:
            dag = adapter.build_arm_dag(spec, arm_name, spec.arms[arm_name], tasks)
            dags[arm_name] = dag
            receipt = adapter.dispatch_arm(dag, dry_run=dry_run)
            receipt = {**receipt, "tasks": tasks}
            receipts[arm_name] = receipt
            rows = [] if dry_run else adapter.collect_arm_results(receipt, timeout_s=timeout_s)
        except (RuntimeError, ValueError, OSError) as exc:
            stop_verdict, stop_reason = "invalid", f"arm {arm_name!r}: {exc}"
            break
        arm_results[arm_name] = rows
        for row in rows:
            total_runs += 1
            spent_usd += float(row.get("cost_usd") or 0.0)
            lost_runs += 1 if row.get("lost") else 0
            eng = str(row.get("engine") or spec.arms[arm_name].get("engine") or "").strip().lower()
            real_runs += 1 if eng and eng != _FIXTURE_ENGINE else 0
            if (global_fixture or _arm_is_fixture(spec.arms[arm_name])) and eng and eng != _FIXTURE_ENGINE:
                stop_verdict, stop_reason = "invalid", f"fixture-only arm {arm_name!r} executed non-fixture run ({eng})"
        if stop_verdict:
            break
        hit = None if dry_run else stop_hit()
        if hit is not None:
            stop_verdict, stop_reason = hit
            break

    summaries = {arm: compute_arm_summary(rows) for arm, rows in arm_results.items()}
    nums: dict[str, Any] = {
        "mode": "dag", "adapter": adapter_name, "design": spec.design, "arm_order": order,
        "tasks_started": total_runs, "expected_pairs": len(tasks), "arms": summaries,
        "routes": {a: r.get("route", "") for a, r in receipts.items()},
        "threads": {a: {str(row.get("task_id")): row.get("thread_id") for row in rows} for a, rows in arm_results.items()},
    }
    if dry_run:
        nums["dry_run"] = True
        nums["dags"] = dags
        res = ResultRecord(id=spec.id, verdict="inconclusive", numbers=nums, generations={}, spent=spent(),
                           reason="dry run: DAGs planned, nothing dispatched")
        return finish(res, "checked")
    if stop_verdict == "invalid":
        return finish(ResultRecord(id=spec.id, verdict="invalid", numbers=nums, generations={}, spent=spent(),
                                   invalid_runs=lost_runs, reason=stop_reason), "invalid")
    control, variant = arm_names[0], arm_names[1]
    c_rows = {str(r.get("task_id")): r for r in arm_results.get(control, [])}
    v_rows = {str(r.get("task_id")): r for r in arm_results.get(variant, [])}
    c_wins = v_wins = ties = 0
    c_cost = v_cost = 0.0
    for tid in sorted(set(c_rows) & set(v_rows)):
        cr, vr = c_rows[tid], v_rows[tid]
        c_cost += float(cr.get("cost_usd") or 0.0)
        v_cost += float(vr.get("cost_usd") or 0.0)
        c_ok, v_ok = bool(cr.get("passed")), bool(vr.get("passed"))
        if c_ok and not v_ok:
            c_wins += 1
        elif v_ok and not c_ok:
            v_wins += 1
        else:
            ties += 1
    verdict, paired = evaluate_paired_rule(spec.rule, control_wins=c_wins, variant_wins=v_wins, ties=ties,
                                           control_cost=c_cost, variant_cost=v_cost, min_pairs=len(tasks))
    nums.update(paired)
    if stop_verdict == "stopped" and (c_wins + v_wins + ties) < len(tasks):
        verdict = "inconclusive"
    if spec.design == "bundle" and control in summaries and variant in summaries:
        winner, baseline = _pick_ablation_arms(arm_names, summaries)
        try:
            nums["ablation_manifest"] = {
                "winner": winner, "baseline": baseline,
                "specs": generate_ablation_specs(spec, winner_arm=winner, baseline_arm=baseline),
            }
        except SpecError as exc:
            nums["ablation_manifest"] = {"winner": winner, "baseline": baseline, "specs": [], "error": str(exc)}
    res = ResultRecord(id=spec.id, verdict=verdict, numbers=nums, generations={}, spent=spent(),
                       invalid_runs=lost_runs, reason=stop_reason)
    return finish(res, "stopped" if stop_verdict == "stopped" else "decided")


def render_summary_md(ledger_path: pathlib.Path) -> str:
    """Render a concise one-page Markdown summary table from data/experiments.jsonl."""
    latest: dict[str, dict[str, Any]] = {}
    if ledger_path.is_file():
        for line in ledger_path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            eid = str(row.get("id") or "")
            if eid:
                latest[eid] = row
    lines = ["# Experiments", "", "| ID | Status | Verdict | Reason |", "|---|---|---|---|"]
    for eid in sorted(latest):
        row = latest[eid]
        lines.append(
            f"| {eid} | {row.get('status', '')} | {row.get('verdict', '')} | {str(row.get('reason', '')).replace('|', '/')} |"
        )
    return "\n".join(lines) + "\n"
