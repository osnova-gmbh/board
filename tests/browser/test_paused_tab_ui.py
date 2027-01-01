"""Playwright E2E tests for the dedicated Paused tab, pure Waiting tab, and Option A contextual primary actions."""
from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "tests" / "fixtures"))

from board.db import SqliteBoardStore
from test_ui_e2e import server, theme_contrast


def pid_alive(pid: int) -> bool:
    """True while process `pid` runs. Kept local: importing board.runs at collection loads the shared board.db,
    and parallel xdist workers then race on its WAL setup ("database is locked")."""
    if sys.platform == "win32":
        import ctypes
        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return bool(ctypes.GetLastError() == 5)  # type: ignore[attr-defined]  # access denied: it exists
        try:
            code = ctypes.c_ulong()
            return not k32.GetExitCodeProcess(h, ctypes.byref(code)) or code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        if os.waitpid(pid, os.WNOHANG)[0] == pid:  # our own exited child: reap it (a zombie still answers kill 0)
            return False
    except ChildProcessError:
        try:
            if Path(f"/proc/{pid}/stat").read_bytes().rpartition(b") ")[2].startswith(b"Z "):
                return False
        except OSError:
            pass
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _make_provider(data: Path) -> Path:
    """Real fake provider script: holds open on KEEP_RUNNING so Working has a genuine live process."""
    script = data / "fake_claude.py"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, sys, time\n"
        "if '--input-format' in sys.argv:\n"
        "    message = json.loads(sys.stdin.readline())\n"
        "    text = message['message']['content'][0]['text']\n"
        "    print(json.dumps({'type': 'user', 'isReplay': True, 'uuid': message['uuid'], 'message': message['message']}), flush=True)\n"
        "else:\n"
        "    message = {}\n"
        "    text = sys.stdin.read()\n"
        "with pathlib.Path(__file__).with_suffix('.calls').open('a') as calls:\n"
        "    calls.write(json.dumps({'pid': os.getpid(), 'text': text}) + '\\n')\n"
        "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'sess-live'}), flush=True)\n"
        "if 'KEEP_RUNNING' in text:\n"
        "    time.sleep(120)\n"
        "answer = 'DONE: ok\\nLEFT: nothing\\nNEEDS YOU: nothing\\nGOAL REACHED: yes'\n"
        "print(json.dumps({'type': 'result', 'subtype': 'success', 'result': answer, 'session_id': 'sess-live', 'user_message_uuids': [message['uuid']] if message else []}), flush=True)\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    if sys.platform != "win32":
        return script
    # Windows cannot start a .py file by its shebang and the board refuses .cmd files: give it a real .exe that runs the script.
    from continuity.stand_in import make_python_cli
    return Path(make_python_cli(data / "bin", script, name="claude"))


def _seed_state(data: Path) -> None:
    now = "2026-12-17T10:00:00Z"
    future = "2099-01-01T00:00:00Z"
    cwd = str(data)
    state = {
        "threads": {
            "ORCH": {
                "id": "ORCH", "title": "orchestrator", "status": "need", "run": "idle",
                "driver": "board", "updated": now, "now": "watching active threads", "cwd": cwd,
            },
            "T101": {
                "id": "T101", "title": "ci watcher dedupe", "status": "need", "run": "idle",
                "complete": True, "driver": "board", "updated": now, "cwd": cwd,
                "done": "deduplicated checks and verified pytest", "needs": "goal reached: accept",
                "whereShort": "board",
            },
            "T102": {
                "id": "T102", "title": "sqlite migration checksum", "status": "need", "run": "idle",
                "complete": True, "driver": "board", "updated": now, "cwd": cwd,
                "done": "added checksum guard", "needs": "goal reached: accept",
                "whereShort": "board",
            },
            "T103": {
                "id": "T103", "title": "staging deploy script", "status": "need", "run": "idle",
                "driver": "board", "updated": now, "now": "waiting for permission", "cwd": cwd,
                "whereShort": "ops",
            },
            "T104": {
                "id": "T104", "title": "pr recovery webhook retry", "status": "need", "run": "idle",
                "driver": "board", "updated": now, "now": "ready to run webhook suite", "cwd": cwd,
                "whereShort": "board",
            },
            "T105": {
                "id": "T105", "title": "mobile auth token refresh", "status": "need", "run": "idle",
                "driver": "board", "updated": now, "now": "stopped mid-run to inspect logs", "cwd": cwd,
                "hold": {"by": "user", "why": "stopped to inspect OAuth logs", "at": now, "stop": True},
                "options": [{"label": "continue here", "text": "The hold is lifted: continue where you stopped.", "rec": False}],
                "whereShort": "board-app",
            },
            "T106": {
                "id": "T106", "title": "night benchmark sweep", "status": "need", "run": "idle",
                "driver": "board", "updated": now, "now": "held by orchestrator until judge lands", "cwd": cwd,
                "hold": {"by": "orchestrator", "why": "waiting for staging judge", "at": now},
                "options": [{"label": "continue here", "text": "The hold is lifted: continue where you stopped.", "rec": False}],
                "whereShort": "board",
            },
            "T107": {
                "id": "T107", "title": "release notes draft", "status": "need", "run": "idle",
                "driver": "board", "updated": now, "now": "scheduled for morning window", "cwd": cwd,
                "startWhen": {"text": "tomorrow 09:00", "conds": [{"kind": "after", "at": future}]},
                "whereShort": "board",
            },
            "T108": {
                "id": "T108", "title": "browser screenshot audit", "status": "working", "run": "idle",
                "driver": "board", "updated": now, "cloud": True, "cloudProvider": "codex", "now": "queued behind active cloud runs", "cwd": cwd,
                "slotWait": {"since": now, "msg": "m108", "text": "waits for a free codex slot (2 running)"},
                "whereShort": "board",
            },
            "T109": {
                "id": "T109", "title": "dependency merge follow-up", "status": "need", "run": "idle",
                "driver": "board", "updated": now, "now": "waiting on upstream PR merge", "cwd": cwd,
                "waitFor": {"text": "PR #925 merged"},
                "whereShort": "board",
            },
            "T110": {
                "id": "T110", "title": "billing copy tweak", "status": "need", "run": "idle",
                "driver": "board", "updated": now, "now": "snoozed copy review", "cwd": cwd,
                "needs": "review updated copy", "snoozeUntil": future,
                "whereShort": "shop-web",
            },
            "T111": {
                "id": "T111", "title": "storage telemetry cleanup", "status": "done", "run": "idle",
                "driver": "board", "updated": now, "done": "merged #913", "cwd": cwd,
                "whereShort": "board",
            },
        },
        "messages": [
            {"id": "m107", "thread": "T107", "state": "pending", "text": "Draft release notes", "at": now},
            {"id": "m108", "thread": "T108", "state": "queued", "text": "Audit screenshots", "at": now},
        ],
        "permissions": [
            {"id": "p103", "thread": "T103", "state": "waiting", "tool": "Bash",
             "input": {"command": "./deploy-staging.sh --dry-run", "description": "staging dry-run"}, "at": now},
        ],
        "batches": {},
        "alwaysAllowed": {},
    }
    database = SqliteBoardStore(data / "board.db")
    database.write_state(state)
    # Keep the seeded cloud queue fail-closed without submitting a real provider job.
    # Startup recovery otherwise drains an artificial slotWait when no cloud run occupies its pool.
    digest = lambda value: hashlib.sha256(value.encode()).hexdigest()
    database.claim_cloud_guard("T108", digest("T108"), "cloud-pending", digest("cloud-pending"),
                               "m108", digest("m108"), {"provider": "codex", "thread": "T108", "run": "cloud-pending"})
    (data / "settings.json").write_text(json.dumps({"ci_watch": False, "settle_routine": False, "agents": "claude"}), encoding="utf-8")


def _launch_live_run(page, url: str, tid: str = "T104") -> None:
    resp = page.request.post(
        "/api/send",
        headers={"Origin": url},
        data={"thread": tid, "text": "KEEP_RUNNING webhook retry verification"},
    )
    assert resp.ok, resp.text()
    expect(page.locator("#n-working")).to_have_text("1")


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width,height", [(1440, 900), (390, 844)])
def test_paused_tab_layout_contrast_and_visual_matrix(tmp_path: Path, theme: str, width: int, height: int) -> None:
    """Verify Option A layout, tab separation, dark contrast, zero overflow, and zero desktop control shift."""
    _seed_state(tmp_path)
    provider = _make_provider(tmp_path)
    shot_dir = Path(os.getenv("BOARD_PAUSED_SHOT_DIR", str(tmp_path / "shots")))
    shot_dir.mkdir(parents=True, exist_ok=True)
    with server(tmp_path, reset=False, claude=provider) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(base_url=url, viewport={"width": width, "height": height})
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.goto(f"{url}/?theme={theme}", wait_until="networkidle")
        expect(page.locator("#rows tr[data-t='ORCH']")).to_be_visible()

        _launch_live_run(page, url, "T104")

        try:
            # Verify 6-tab order, counts, and absence of legacy table-chrome resume-held button.
            assert page.locator(".toolbar .threads-tabs .tab").evaluate_all("els => els.map(e => e.dataset.f)") == [
                "need", "working", "paused", "waiting", "done", "all",
            ]
            expect(page.locator("table #resume-held")).to_have_count(0)
            expect(page.locator("#waiting-actions")).to_have_count(0)
            expect(page.locator("#n-need")).to_have_text("3")
            expect(page.locator("#n-working")).to_have_text("1")
            expect(page.locator("#n-paused")).to_have_text("2")
            expect(page.locator("#n-waiting")).to_have_text("4")
            expect(page.locator("#n-done")).to_have_text("1")
            expect(page.locator("#n-all")).to_have_text("11")

            # Anchor baseline for desktop zero-shift check when switching to Done / All.
            stats_box_before = page.locator("#dash-open").bounding_box()
            new_box_before = page.locator("#new-thread").bounding_box()
            gear_box_before = page.locator("#menu-btn").bounding_box()

            expected_per_tab = [
                ("need", {"ORCH", "T101", "T102", "T103"}, "accept (2)"),
                ("working", {"ORCH", "T104"}, "stop (1)"),
                ("paused", {"ORCH", "T105", "T106"}, "resume (1)"),
                ("waiting", {"ORCH", "T107", "T108", "T109", "T110"}, "start (2)"),
                ("done", {"ORCH", "T111"}, None),
                ("all", {"ORCH", *(f"T{n}" for n in range(101, 112))}, None),
            ]
            for tab_key, expected_ids, expected_label in expected_per_tab:
                if tab_key in ("done", "all"):
                    with page.expect_response(f"**/api/threads?tab={tab_key}"):
                        page.locator(f'.toolbar .tab[data-f="{tab_key}"]').click()
                else:
                    page.locator(f'.toolbar .tab[data-f="{tab_key}"]').click()
                expect(page.locator(f'.toolbar .tab[data-f="{tab_key}"]')).to_have_attribute("aria-selected", "true")
                expect(page.locator("#rows tr[data-t]")).to_have_count(len(expected_ids))
                actual_ids = set(page.locator("#rows tr[data-t]").evaluate_all("els => els.map(e => e.dataset.t)"))
                assert actual_ids == expected_ids, (tab_key, actual_ids, expected_ids)
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (theme, width, tab_key)

                btn = page.locator("#accept-done")
                if expected_label is None:
                    expect(btn).to_be_hidden()
                    if width > 820:
                        assert abs(page.locator("#dash-open").bounding_box()["x"] - stats_box_before["x"]) <= 1
                        assert abs(page.locator("#new-thread").bounding_box()["x"] - new_box_before["x"]) <= 1
                        assert abs(page.locator("#menu-btn").bounding_box()["x"] - gear_box_before["x"]) <= 1
                else:
                    expect(btn).to_be_visible()
                    expect(btn).to_have_text(expected_label)
                    box = btn.bounding_box()
                    assert box and box["x"] >= 0 and box["x"] + box["width"] <= width + 1, (theme, width, tab_key, box)
                    if theme == "dark":
                        theme_contrast(page, "#accept-done", 7.0)
                    if tab_key == "paused" and theme == "dark":
                        theme_contrast(page, ".pill.paused", 4.5)

                if tab_key in ("need", "paused", "waiting", "done"):
                    page.locator(".toolbar").evaluate("el => el.scrollIntoView({block: 'start', behavior: 'instant'})")
                    page.screenshot(path=shot_dir / f"live-{width}-{theme}-{tab_key}.png", animations="disabled")

                if tab_key == "working":
                    btn.click()
                    expect(page.locator("#stop-confirm")).to_be_visible()
                    expect(page.locator("#stop-confirm-msg")).to_have_text("stop 1 running?")
                    for cid in ("#stop-confirm-go", "#stop-confirm-no"):
                        cbox = page.locator(cid).bounding_box()
                        assert cbox and cbox["x"] >= 0 and cbox["x"] + cbox["width"] <= width + 1, (theme, width, cid, cbox)
                    if theme == "dark":
                        theme_contrast(page, "#stop-confirm-go", 7.0)
                    page.locator(".toolbar").evaluate("el => el.scrollIntoView({block: 'start', behavior: 'instant'})")
                    page.screenshot(path=shot_dir / f"live-{width}-{theme}-working-confirm.png", animations="disabled")
                    page.locator("#stop-confirm-no").click()
                    expect(page.locator("#stop-confirm")).to_be_hidden()
                    expect(btn).to_be_visible()
        finally:
            page.request.post("/api/stop", headers={"Origin": url}, data={"thread": "T104"})

        assert not errors, errors
        browser.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width,height", [(1440, 900), (390, 844)])
def test_contextual_primary_actions_end_to_end(tmp_path: Path, theme: str, width: int, height: int) -> None:
    """Exercise all four contextual primary actions end-to-end against real HTTP, process lifecycle & SQLite."""
    _seed_state(tmp_path)
    provider = _make_provider(tmp_path)
    with server(tmp_path, reset=False, claude=provider) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(base_url=url, viewport={"width": width, "height": height})
        page.goto(f"{url}/?theme={theme}", wait_until="networkidle")
        _launch_live_run(page, url, "T104")

        # Observe the actual child, rather than treating status=working as process evidence.
        calls = tmp_path / "fake_claude.calls"  # the script writes it next to itself
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            entries = [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
            active = next((entry for entry in entries if "KEEP_RUNNING" in entry["text"]), None)
            if active and pid_alive(active["pid"]):
                break
            time.sleep(0.05)
        else:
            raise AssertionError("provider never received the live run over stdin")
        live_pid = active["pid"]

        # 1. Needs you -> accept (2): closes T101 and T102, leaves T103 permission card untouched.
        expect(page.locator("#accept-done")).to_have_text("accept (2)")
        with page.expect_response("**/api/accept-done") as resp:
            page.locator("#accept-done").click()
        assert resp.value.status == 200
        assert set(resp.value.json()["closed"]) == {"T101", "T102"}
        expect(page.locator("#n-need")).to_have_text("1")
        expect(page.locator("#n-done")).to_have_text("3")
        expect(page.locator("#accept-done")).to_be_disabled()

        # 2. Working -> stop (1) with inline confirm -> kills real T104 process and moves T104 to Paused.
        page.locator('.toolbar .tab[data-f="working"]').click()
        expect(page.locator("#accept-done")).to_have_text("stop (1)")
        page.locator("#accept-done").click()
        expect(page.locator("#stop-confirm")).to_be_visible()
        with page.expect_response("**/api/stop-all") as resp:
            page.locator("#stop-confirm-go").click()
        assert resp.value.status == 200
        assert resp.value.json()["stopped"] == ["T104"]
        expect(page.locator("#n-working")).to_have_text("0", timeout=15000)
        expect(page.locator("#n-paused")).to_have_text("3")
        assert not pid_alive(live_pid), "Stop left the provider child alive"

        # 3. Paused -> resume (1): only orchestrator-held T106 lifts; the owner's holds on T104 (stopped) and T105 stay.
        page.locator('.toolbar .tab[data-f="paused"]').click()
        expect(page.locator("#accept-done")).to_have_text("resume (1)")
        with page.expect_response("**/api/resume-held") as resp:
            page.locator("#accept-done").click()
        assert resp.value.status == 200
        assert set(resp.value.json()["resumed"]) == {"T106"}
        expect(page.locator("#n-paused")).to_have_text("2")
        expect(page.locator("#accept-done")).to_be_disabled()
        state = page.request.get("/api/state").json()
        assert state["threads"]["T106"]["tab"] != "paused"
        assert state["threads"]["T104"]["hold"]["by"] == "user" and state["threads"]["T105"]["hold"]["by"] == "user"
        assert "hold" not in state["threads"]["T106"]

        # 4. Waiting -> start (2): starts startWhen T107 & wakes snoozed T110, leaves slotWait T108 & waitFor T109 intact.
        page.locator('.toolbar .tab[data-f="waiting"]').click()
        expect(page.locator("#accept-done")).to_have_text("start (2)")
        with page.expect_response("**/api/start-waiting") as resp:
            page.locator("#accept-done").click()
        assert resp.value.status == 200
        body = resp.value.json()
        assert body["started"] == ["T107"]
        assert body["woken"] == ["T110"]
        expect(page.locator("#n-waiting")).to_have_text("2")
        expect(page.locator("#accept-done")).to_be_disabled()
        state = page.request.get("/api/state").json()
        assert state["threads"]["T108"]["tab"] == "waiting"
        assert state["threads"]["T108"]["slotWait"]["msg"] == "m108"
        assert state["threads"]["T109"]["tab"] == "waiting"
        assert "snoozeUntil" not in state["threads"]["T110"]

        # Verify persisted SQLite state matches HTTP outcomes.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            saved = SqliteBoardStore(tmp_path / "board.db").read_state()
            if saved and saved["threads"]["T101"]["status"] == "done" and "startWhen" not in saved["threads"]["T107"]:
                break
            time.sleep(0.05)
        else:
            raise AssertionError("SQLite store did not persist contextual primary action updates")

        browser.close()

    # Restart the real server on the same isolated database: accepted and held work stays put.
    with server(tmp_path, reset=False, claude=provider) as (url, _), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
        page = browser.new_page(base_url=url, viewport={"width": width, "height": height})
        page.goto(f"{url}/?theme={theme}", wait_until="networkidle")
        state = page.request.get("/api/state").json()
        assert state["threads"]["T101"]["status"] == "done"
        assert state["threads"]["T102"]["status"] == "done"
        assert "hold" not in state["threads"]["T106"]
        assert state["threads"]["T108"]["slotWait"]["msg"] == "m108"
        assert state["threads"]["T109"]["tab"] == "waiting"
        assert "startWhen" not in state["threads"]["T107"]
        assert "snoozeUntil" not in state["threads"]["T110"]
        browser.close()
