"""Exercise the paired CLI protocol with isolated arithmetic processes."""

import json
import os
import subprocess
import sys

import pytest


@pytest.mark.skipif(os.name != "posix", reason="executable shebang")
@pytest.mark.parametrize("budget,extra,expected", [
    (1, [], "confirmed"),
    (1, ["--bundle"], "confirmed"),
    (1, ["bad-canary"], "invalid"),
    (1, ["also-zero"], "confirmed"),
    (1, ["also-zero", "mismatch"], "invalid"),
    (0.005, [], "invalid"),
    (0.195, ["also-zero"], "inconclusive"),
])
def test_model_comparison(tmp_path, budget, extra, expected):
    cli = tmp_path / "arithmetic"
    cli.write_text(
        f"#!{sys.executable}\n"
        + """
import json, sys, re
model = sys.argv[sys.argv.index('--model')+1]
numbers = list(map(int, re.findall(r'\\d+', sys.argv[-1])))
answer = numbers[0]*numbers[1] if numbers and model in ('multiply', 'checked-multiply') else 0
if not numbers and model != "bad-canary": answer = "OK"
if model == "checked-multiply" and numbers and "Double-check" not in sys.argv[-1]: answer = 0
if model == "mismatch": model = "unexpected"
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
            "checked-multiply" if "--bundle" in extra else "multiply",
            *extra,
            "--cli",
            str(cli),
            "--out",
            str(out),
            "--usd",
            str(budget),
        ],
        env=dict(os.environ, BOARD_DATA=str(tmp_path), BOARD_FIXTURE_AGENT="0", PROOF_MARKER="private-environment-value"),
        timeout=30,
    )
    report = json.loads((out / "report.json").read_text())
    assert report["verdict"] == expected, report
    assert proc.returncode == int(expected == "invalid")
    assert expected in (out / "report.md").read_text()
    receipts = report["receipts"]
    assert all(set(r) == {"arm", "task", "verified", "cost_usd"} for r in receipts)
    assert "private-environment-value" not in json.dumps(report)
    if expected == "confirmed":
        assert report["arms"]["control"]["pass_rate"] == 0
        arm = report["arms"]["variant"]
        assert arm["pass_rate"] == 1
        assert arm["tokens_total"] == 60
        assert arm["total_cost_usd"] == 0.06
        assert arm["mean_latency_s"] > 0
        if "--bundle" in extra:
            assert report["spent"]["usd"] == 0.28
            assert report["canary_usd"] == 0.04
            assert len(receipts) == 28 and all(r["verified"] for r in receipts)
            assert [r["task"] for r in receipts[:4]] == ["canary"] * 4
            assert report["arms"]["model_only"]["pass_rate"] == 0
            assert report["arms"]["prompt_only"]["pass_rate"] == 0
            manifest = report["numbers"]["ablation_manifest"]
            assert (manifest["winner"], manifest["baseline"]) == ("variant", "control")
            assert [item["ablates"] for item in manifest["specs"]] == ["model", "prompt_template"]
            for item, name in zip(manifest["specs"], ("prompt_only", "model_only"), strict=True):
                assert item["arms"]["ablate_" + item["ablates"]] == report["models"][name]
            assert "Bundle winner: variant vs control" in (out / "report.md").read_text()
            return
        if not extra:
            assert report["spent"]["usd"] == 0.14
            assert report["numbers"]["tasks_started"] == 12
            return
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
        evidence = (out / "E-462-invalid-receipt.json").read_text()
        assert "private-environment-value" not in evidence
        if "bad-canary" in extra:
            assert "canary response mismatch" in evidence
            assert report["canary_usd"] == 0.03
            assert not receipts[-1]["verified"]
        elif extra:
            assert "served model mismatch" in evidence
            assert len(json.loads(evidence)["receipts"]) == 4
