"""A master board's page: its node's threads in the list, read-only, tagged with their board and mirror age, and the
new-thread form's "runs on" choice placing a thread on that node. Two real board processes on loopback."""
from __future__ import annotations

import json
import os
import socket
import sys
import time
from contextlib import ExitStack
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "tests" / "fixtures"))

from board.db import SqliteBoardStore
from board.federation_crypto import generate_keypair
from test_ui_e2e import server


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _keys(data: Path, creds: dict) -> None:
    (data / "runtime").mkdir(parents=True, exist_ok=True)
    (data / "runtime" / "federation-keys.json").write_text(json.dumps(creds), encoding="utf-8")


def _thread_on(data: Path, title: str) -> dict | None:
    state = SqliteBoardStore(data / "board.db").read_state() or {"threads": {}}
    return next((t for t in state["threads"].values() if t.get("title") == title), None)


def test_master_lists_node_threads_read_only_and_places_one_there(tmp_path: Path) -> None:
    node_data, master_data = tmp_path / "node", tmp_path / "master"
    node_data.mkdir()
    master_data.mkdir()
    mk, mpriv, mpub = generate_keypair(issuer="main")
    _, npriv, npub = generate_keypair(issuer="node-a")
    fed_port = _free_port()
    _keys(node_data, {"node_private_key_b64": npriv})
    _keys(master_data, {"peers": {"node-a": {"private_key_b64": mpriv}}})
    node_settings = {"federation": {"mode": "node", "board_id": "node-a", "remote_port": fed_port, "trusted_keys": [
        {"key_id": mk, "issuer_board": "main", "public_key_b64": mpub, "role": "master"}]}}
    master_settings = {"agents": "claude", "federation": {
        "mode": "master", "board_id": "main", "poll_interval_s": 0.5, "outbox_interval_s": 0.2,
        "peers": {"node-a": {"url": f"http://127.0.0.1:{fed_port}", "key_id": mk, "peer_public_key_b64": npub}}}}
    quiet = {"BOARD_SWEEP_AFTER_S": "3600"}
    with ExitStack() as stack:
        stack.enter_context(server(node_data, settings=node_settings, overrides=quiet))
        url, _ = stack.enter_context(server(master_data, settings=master_settings, overrides=quiet))
        pw = stack.enter_context(sync_playwright())
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(base_url=url, viewport={"width": 1440, "height": 900})
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(url, wait_until="networkidle")

        # the "runs on" choice offers the node, once the master knows its fleet
        page.locator("#new-thread").click()
        runs = page.locator("#nt-runs")
        expect(runs.locator('option[value="board:node-a"]')).to_have_count(1, timeout=20000)
        runs.select_option("board:node-a")
        page.locator("#nt-msg").fill("draft the release notes")
        page.locator("#nt-go").click()
        expect(page.locator("#nt")).not_to_be_visible()

        # made on the node, in its cloud
        deadline = time.monotonic() + 20
        made = None
        while time.monotonic() < deadline and not made:
            made = _thread_on(node_data, "draft the release notes")
            time.sleep(0.2)
        assert made and made["cloud"] is True

        # listed on the master: read-only, with its board and the age of the master's copy
        page.locator('.toolbar .tab[data-f="all"]').click()
        row = page.locator(f'tr[data-remote="node-a/{made["id"]}"]')
        expect(row).to_be_visible(timeout=20000)
        expect(row.locator(".row-where")).to_contain_text("on node-a · mirror")
        expect(row.locator("button")).to_have_count(0)                  # nothing to click: it is the node's thread
        row.click()
        expect(page.locator("#conv")).not_to_contain_text("draft the release notes")
        page.screenshot(path=str(tmp_path / "federation-fleet-rows.png"), animations="disabled")
        assert page.locator('tr[data-remote$="/ORCH"], tr[data-remote$="/orch"]').count() == 0   # not the node's orchestrator
        page.set_viewport_size({"width": 390, "height": 844})
        row.scroll_into_view_if_needed()
        page.screenshot(path=str(tmp_path / "federation-fleet-rows-phone.png"), animations="disabled")
        out = os.getenv("BOARD_SCREENSHOTS")
        if out:
            for name in ("federation-fleet-rows.png", "federation-fleet-rows-phone.png"):
                Path(out, name).write_bytes((tmp_path / name).read_bytes())
        assert errors == []
        browser.close()
