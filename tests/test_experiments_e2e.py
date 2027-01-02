"""Exercise the paired CLI protocol with isolated arithmetic processes."""

import json
import os
import subprocess
import sys

import pytest


@pytest.mark.skipif(os.name != "posix", reason="executable shebang")
@pytest.mark.parametrize("budget,expected", [(1, "confirmed"), (0.005, "invalid"), (0.195, "inconclusive")])
def test_model_comparison(tmp_path, budget, expected):
    cli = tmp_path / "arithmetic"
    cli.write_text(
        f"#!{sys.executable}\n"
        + """
import json, sys, re
model = sys.argv[sys.argv.index('--model')+1]
numbers = list(map(int, re.findall(r'\\d+', sys.argv[-1])))
answer = numbers[0]*numbers[1] if numbers and model == 'multiply' else 0
print(json.dumps(dict(result=str(answer), modelUsage={model:{}}, total_cost_usd=.01,
                      usage=dict(input_tokens=8, output_tokens=2))))
""",
        encoding="utf-8",
    )
    cli.chmod(0o700)
    out = tmp_path / "proof"
    proc = subprocess.run(
        [
            sys.executable,
            "scripts/run_live_experiment_proof.py",
            "zero",
            "multiply",
            "also-zero",
            "--cli",
            str(cli),
            "--out",
            str(out),
            "--usd",
            str(budget),
        ],
        env=dict(os.environ, BOARD_DATA=str(tmp_path), BOARD_FIXTURE_AGENT="0"),
        timeout=30,
    )
    report = json.loads((out / "report.json").read_text())
    assert report["verdict"] == expected, report
    assert proc.returncode == int(expected == "invalid")
    assert expected in (out / "report.md").read_text()
    if budget == 1:
        assert report["arms"]["control"]["pass_rate"] == 0
        arm = report["arms"]["variant"]
        assert arm["pass_rate"] == 1
        assert arm["tokens_total"] == 60
        assert arm["total_cost_usd"] == 0.06
        assert arm["mean_latency_s"] > 0
        assert report["canary_usd"] == 0.03
        assert report["spent"]["usd"] == 0.21
        numbers = report["numbers"]
        assert numbers["tasks_started"] == 18
        assert numbers["control_cost_usd"] == numbers["variant_cost_usd"] == 0.06
        assert numbers["comparisons"]["variant"]["variant_wins"] == 6
        assert numbers["comparisons"]["variant_2"]["ties"] == 6
        assert "variant_2: inconclusive (6 pairs)" in (out / "report.md").read_text()
    elif expected == "inconclusive":
        assert report["numbers"]["tasks_started"] == 17
    else:
        assert report["arms"]["variant"]["tasks_total"] == 0
