"""The real-gateway interop workflow never reports success for a run that did not happen: without the cogit-core token
the interop job is skipped (a neutral check) and the token job says why, in a warning and the step summary.
Runs the token check's own shell with and without the token. Run: uv run pytest tests/test_gateway_interop_workflow.py
"""
from __future__ import annotations

import os
import pathlib
import shutil
import subprocess

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "gateway-interop.yml"


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _run_token_check(tmp_path: pathlib.Path, has_token: str) -> tuple[subprocess.CompletedProcess[str], str, str]:
    step = next(s for s in _workflow()["jobs"]["token"]["steps"] if s.get("id") == "check")
    assert step["env"]["HAS_TOKEN"] == "${{ secrets.COGIT_CORE_READ_TOKEN != '' }}"
    out, summary = tmp_path / "output", tmp_path / "summary"
    out.touch()
    summary.touch()
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("bash is required to run the workflow step")
    res = subprocess.run([bash, "-e", "-c", step["run"]], capture_output=True, text=True, timeout=30, check=False,
                         env={**os.environ, "HAS_TOKEN": has_token, "GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": str(summary)})
    return res, out.read_text(encoding="utf-8"), summary.read_text(encoding="utf-8")


def test_the_interop_job_is_skipped_not_passed_without_the_token():
    jobs = _workflow()["jobs"]
    interop = jobs["gateway-interop"]
    assert interop["needs"] == "token"
    assert interop["if"] == "needs.token.outputs.available == 'true'"
    assert jobs["token"]["outputs"]["available"] == "${{ steps.check.outputs.available }}"
    # every step of the interop job runs once the job runs: no step may be switched off one by one, which let the job
    # finish green with all of its work skipped
    for step in interop["steps"]:
        assert "if" not in step, step
    names = [s.get("name", s.get("uses")) for s in interop["steps"]]
    assert "Federation tests against the real gateway (must not skip)" in names


def test_a_missing_token_is_reported_and_turns_the_interop_job_off(tmp_path):
    res, output, summary = _run_token_check(tmp_path, "false")
    assert res.returncode == 0, res.stderr
    assert output.strip() == "available=false"
    assert "::warning title=gateway-interop skipped::Real-gateway interop NOT run" in res.stdout
    assert "Real-gateway interop NOT run" in summary


def test_a_present_token_turns_the_interop_job_on(tmp_path):
    res, output, summary = _run_token_check(tmp_path, "true")
    assert res.returncode == 0, res.stderr
    assert output.strip() == "available=true"
    assert "::warning" not in res.stdout
    assert summary == ""
