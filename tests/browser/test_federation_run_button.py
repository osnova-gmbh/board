"""The page's "run it here" button: a message another board sent waits until it is clicked, then runs on this machine."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "tests" / "fixtures"))

from board.db import SqliteBoardStore
from test_ui_e2e import server


def _provider(data: Path) -> str:
    from continuity.stand_in import make_python_cli
    script = data / "fake_claude.py"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, pathlib, sys\n"
        "message = json.loads(sys.stdin.readline())\n"
        "text = message['message']['content'][0]['text']\n"
        "print(json.dumps({'type': 'user', 'isReplay': True, 'uuid': message['uuid'], 'message': message['message']}), flush=True)\n"
        "pathlib.Path(__file__).with_suffix('.calls').open('a').write(json.dumps(text) + '\\n')\n"
        "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'sess-fed'}), flush=True)\n"
        "print(json.dumps({'type': 'result', 'subtype': 'success', 'result': 'DONE: ok\\nLEFT: nothing\\nNEEDS YOU: nothing\\nGOAL REACHED: no',"
        " 'session_id': 'sess-fed', 'user_message_uuids': [message['uuid']]}), flush=True)\n",
        encoding="utf-8")
    return make_python_cli(data / "provider-bin", script, name="claude")


def _seed(data: Path) -> None:
    now = "2026-12-17T10:00:00Z"
    state = {
        "threads": {
            "ORCH": {"id": "ORCH", "title": "orchestrator", "status": "need", "run": "idle", "driver": "board",
                     "updated": now, "cwd": str(data)},
            "T201": {"id": "T201", "title": "work sent from another board", "status": "need", "run": "idle",
                     "driver": "board", "updated": now, "cwd": str(data), "cloud": False, "federationHeld": True,
                     "needs": "a message from another board waits: click to run it on this machine"},
        },
        "messages": [{"id": "fm1", "thread": "T201", "state": "queued", "text": "FEDERATED build the report", "at": now,
                      "source": "federation", "principal": "federation:master", "auto": True, "untrusted_remote": True,
                      "federationHeld": True}],
        "permissions": [], "batches": {}, "alwaysAllowed": {},
    }
    SqliteBoardStore(data / "board.db").write_state(state)
    (data / "settings.json").write_text(json.dumps({"ci_watch": False, "settle_routine": False, "agents": "claude"}), encoding="utf-8")


def test_run_it_here_button_starts_the_held_message_and_nothing_else_does(tmp_path: Path) -> None:
    _seed(tmp_path)
    provider = _provider(tmp_path)
    with server(tmp_path, reset=False, claude=provider) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(base_url=url, viewport={"width": 1440, "height": 900})
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(url, wait_until="networkidle")
        button = page.get_by_role("button", name="run it here")
        expect(button).to_be_visible()
        time.sleep(3)                                   # the queue sweep and startup recovery have had their turn
        assert not (tmp_path / "fake_claude.calls").exists()
        page.screenshot(path=str(tmp_path / "federation-run-button.png"), animations="disabled")
        button.click()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not (tmp_path / "fake_claude.calls").exists():
            time.sleep(0.3)
        assert "FEDERATED build the report" in (tmp_path / "fake_claude.calls").read_text()
        state = page.request.get("/api/state").json()
        assert not state["threads"]["T201"].get("federationHeld")
        assert errors == []
        browser.close()
