"""Run two to four exact model IDs through a trusted CLI (-p --model ID --output-format json).

Example: uv run python scripts/run_live_experiment_proof.py MODEL_A MODEL_B --usd 2 --out proof
Add --bundle with two IDs to cross both models with direct and double-check prompts (28 calls including probes).
The first comparison is primary. Additional variants are exploratory.
The spend stop is checked between tasks. Canaries count toward the budget and are reported separately.
"""

import argparse
import json
import math
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from board.experiments.preflight import Turn1Receipt, Turn1Expectation, verify_turn1_events
from board.experiments.runner import run_paired_tasks
from board.experiments.spec import compute_arm_summary, spec_from_dict


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("models", nargs="+")
    parser.add_argument("--bundle", action="store_true", help="run both prompt treatments on each of two models")
    parser.add_argument("--cli", default="claude")
    parser.add_argument("--usd", type=float, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if os.getenv("BOARD_FIXTURE_AGENT", "").strip().lower() in {"1", "on", "yes", "true"}:
        parser.error("live execution disabled in fixture mode")
    if not 2 <= len(args.models) <= 4 or any(not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]*", m) for m in args.models):
        parser.error("provide two to four exact model IDs")
    if len(set(args.models)) != len(args.models) or not math.isfinite(args.usd) or args.usd <= 0:
        parser.error("provide distinct models and a positive finite budget")
    if args.bundle and len(args.models) != 2:
        parser.error("--bundle requires exactly two models")
    out = args.out
    out.mkdir(parents=True, exist_ok=False)
    names = ("control", "variant", "variant_2", "variant_3")
    arms = {names[i]: {"model": model} for i, model in enumerate(args.models)}
    if args.bundle:
        direct = "{prompt}"
        checked = "Double-check the calculation silently. {prompt}"
        first, second = args.models
        arms = {
            "control": {"model": first, "prompt_template": direct},
            "variant": {"model": second, "prompt_template": checked},
            "model_only": {"model": second, "prompt_template": direct},
            "prompt_only": {"model": first, "prompt_template": checked},
        }
    tasks = [
        {"id": str(i), "prompt": f"Return only the integer product of {i} and {i + 17}.", "answer": str(i * (i + 17))}
        for i in range(31, 37)
    ]
    spec = spec_from_dict(
        dict(
            id="E-462",
            case_study=True,
            title="Live arithmetic model comparison",
            mode="paired_tasks",
            hypothesis="Changing the model and prompt improves exact answer accuracy" if args.bundle else "Changing model improves exact answer accuracy",
            factor={"bundle": ["model", "prompt_template"]} if args.bundle else {"setting": "model"},
            arms=arms,
            workload={"tasks": "products", "task_count": len(tasks), "repeats": 1},
            unit="task pair",
            primary="exact answer",
            guardrails=["cost", "latency"],
            rule="two directional exact sign tests at 0.05",
            sample="six pairs",
            treatment_check="exact served model",
            where="local",
            status="proposed",
            budget=dict(max_real_runs=len(tasks) * len(arms), usd=args.usd, window_share=0.1, gh_calls=0, boards=4, hours=1),
        )
    )
    rows: dict[str, list[dict[str, Any]]] = {name: [] for name in arms}
    env = dict(os.environ, BOARD_NO_FAILOVER="1")
    probe_cost = 0.0

    receipts: list[dict[str, Any]] = []

    def invoke(task, model):
        start = time.monotonic()
        try:
            proc = subprocess.run(
                [args.cli, "-p", "--model", model, "--output-format", "json", "--tools", "", task["prompt"]],
                capture_output=True,
                timeout=90,
                env=env,
                cwd=out,
                check=True,
            )
            data = json.loads(proc.stdout)
            usage = data["usage"]
            cost = float(data["total_cost_usd"])
            counts = usage["input_tokens"], usage["output_tokens"]
            if any(type(n) is not int or n < 0 for n in counts) or not isinstance(data["modelUsage"], dict):
                raise ValueError
            tokens = sum(counts)
            if data.get("is_error") or not math.isfinite(cost) or cost < 0 or tokens <= 0:
                raise ValueError
            events = [{"type": "system", "subtype": "init", "model": key} for key in data["modelUsage"]]
            events.append({"type": "result"})
            receipt = verify_turn1_events(events, Turn1Expectation(served_model=model), observed_env={"BOARD_NO_FAILOVER": env["BOARD_NO_FAILOVER"]})
            if not receipt.ok:
                receipt = Turn1Receipt(False, "served model mismatch")
            return dict(
                turn1_receipt=receipt,
                tokens=tokens,
                cost_usd=cost,
                real_run=True,
                latency_s=time.monotonic() - start,
                passed=data["result"].strip() == task["answer"],
            )
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
            return dict(turn1_receipt=Turn1Receipt(False, "execution or usage failure"), lost=True)

    def record(name, task_id, row):
        receipt = row["turn1_receipt"]
        receipts.append(dict(arm=name, task=task_id, verified=receipt.ok, cost_usd=row.get("cost_usd")))

    def probe(name, cfg, expect):
        nonlocal probe_cost
        if probe_cost >= args.usd:
            return Turn1Receipt(False, "canary budget exhausted")
        row = invoke({"prompt": "Reply only OK", "answer": "OK"}, cfg["model"])
        if row["turn1_receipt"].ok and not row["passed"]:
            row["turn1_receipt"] = Turn1Receipt(False, "canary response mismatch")
        record(name, "canary", row)
        probe_cost += row.get("cost_usd", 0)
        if probe_cost >= args.usd:
            return Turn1Receipt(False, "canary budget exhausted")
        return row["turn1_receipt"]

    def execute(task, name, cfg):
        prompt = cfg.get("prompt_template", "{prompt}").format(prompt=task["prompt"])
        row = invoke({**task, "prompt": prompt}, cfg["model"])
        record(name, task["id"], row)
        if row["turn1_receipt"].ok:
            rows[name].append(row)
        return row

    result = run_paired_tasks(spec, tasks, executor=execute, probe=probe, probe_spend_usd=lambda: probe_cost,
                              ledger_path=out / "ledger.jsonl", evidence_dir=out)
    summaries = {name: compute_arm_summary(values) for name, values in rows.items()}
    report = dict(verdict=result.verdict, numbers=result.numbers, models=arms, arms=summaries, spent=result.spent, canary_usd=probe_cost)
    report["receipts"] = receipts
    (out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    lines = [
        f"# Verdict: {result.verdict}",
        "",
        f"Canaries USD: {probe_cost}",
        "",
        "Arm | Runs | Tokens | USD | Mean seconds | Pass rate",
        "---|---|---|---|---|---",
    ]
    for name, s in summaries.items():
        lines.append(
            f"{name} | {s['tasks_total']} | {s['tokens_total']} | {s['total_cost_usd']} | {s['mean_latency_s']} | {s['pass_rate']}"
        )
    if "comparisons" in result.numbers:
        lines.extend(["", "Each variant vs control (first comparison primary, others exploratory)", ""])
        for name, stats in result.numbers["comparisons"].items():
            lines.append(f"- {name}: {stats['verdict']} ({stats['pairs']} pairs)")
    manifest = result.numbers.get("ablation_manifest")
    if manifest:
        lines.extend(["", f"Bundle winner: {manifest['winner']} vs {manifest['baseline']}"])
        lines.extend(f"- Revert {item['ablates']}" for item in manifest["specs"])
    (out / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return int(result.verdict == "invalid")


if __name__ == "__main__":
    raise SystemExit(main())
