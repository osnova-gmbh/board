import json
import os
import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import verify_board_opendive_e2e as runner


def test_board_clicks(tmp_path, monkeypatch):
    monkeypatch.delenv("BOARD_OPENDIVE", raising=False)
    if not os.getenv("BOARD_CHROMIUM") and not shutil.which("chromium"):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            if not Path(pw.chromium.executable_path).exists():
                pytest.skip("install Chromium for browser verification")
    if not os.getenv("BOARD_CHROMIUM") and shutil.which("chromium"):
        monkeypatch.setenv("BOARD_CHROMIUM", str(shutil.which("chromium")))
    runner.run(tmp_path)
    metrics = json.loads((tmp_path / "metrics.json").read_text())
    for name, _, _ in runner.STEPS:
        assert (tmp_path / f"{name}.png").read_bytes().startswith(b"\x89PNG")
        clocks = metrics[name]
        assert clocks["app"] > 0
        assert clocks["total"] == round(sum(clocks[key] for key in runner.bench.CLOCKS), 2)
