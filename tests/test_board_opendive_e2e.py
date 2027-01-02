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


def test_driver_session(tmp_path):
    endpoint = tmp_path / "endpoint.py"
    endpoint.write_text("""
import base64
import io
import json
import sys
from PIL import Image

assert sys.argv[1:] == ["mcp", "--direct", "--legacy-mcp"]
def receive(method):
    message = json.loads(input())
    assert message["jsonrpc"] == "2.0" and message["method"] == method
    return message

def reply(message, result):
    print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)

init = receive("initialize")
reply(init, {"protocolVersion": init["params"]["protocolVersion"], "capabilities": {"tools": {}}})
assert "id" not in receive("notifications/initialized")
shot = receive("tools/call")
assert shot["params"] == {"name": "get_desktop_state", "arguments": {"max_image_dimension": 0}}
image = io.BytesIO()
Image.new("RGB", (1440, 900)).save(image, "JPEG")
reply(shot, {"content": [{"type": "image", "mimeType": "image/jpeg",
                           "data": base64.b64encode(image.getvalue()).decode()}]})
click = receive("tools/call")
assert click["params"] == {"name": "click", "arguments": {"scope": "desktop", "x": 51, "y": 72}}
reply(click, {"content": []})
reply(receive("tools/call"), {"isError": True, "content": []})
""")
    with runner.connect(sys.executable, str(endpoint)) as driver:
        assert driver.capture().startswith(b"\x89PNG")
        driver.click(51, 72)
        with pytest.raises(RuntimeError, match="rejected click"):
            driver.click(51, 72)
    assert driver.process.poll() is not None
