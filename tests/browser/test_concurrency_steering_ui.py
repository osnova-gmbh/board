"""Live Playwright UI & server verification for multithreaded concurrency, parallel intake, and live steering."""
from __future__ import annotations

import io
import json
import os
import socket
import sys
import textwrap
import time
import zipfile
from contextlib import ExitStack, closing, contextmanager
from http.client import HTTPConnection, HTTPException
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from http_board import HTTPBoard
from test_server_restart_http import SUPERVISOR

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(os.getenv("BOARD_UAT_OUT", str(ROOT / "uat-artifacts"))) / "concurrency-ui"


def _make_stub_exe(folder: Path, name: str, script: Path) -> str:
    folder.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        exe = folder / name
        exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        exe.chmod(0o755)
        return str(exe)
    try:
        import distlib  # type: ignore[import-not-found]
    except ImportError:
        import pip._vendor.distlib as distlib
    exe = folder / f"{name}.exe"
    launcher = (Path(distlib.__file__).parent / "t64.exe").read_bytes()
    body = io.BytesIO()
    with zipfile.ZipFile(body, "w") as z:
        z.writestr("__main__.py", f"import runpy\nrunpy.run_path({str(script)!r}, run_name='__main__')\n")
    exe.write_bytes(launcher + b'#!"' + sys.executable.encode() + b'"\n' + body.getvalue())
    return str(exe)


RELEASE_CONTROL = textwrap.dedent("""
    import os, pathlib, time
    def released(name):
        return (pathlib.Path(os.environ["FAKE_RELEASE_DIR"]) / name).exists()
    def wait_for_release(name):
        deadline = time.monotonic() + 45
        while not released(name):
            if time.monotonic() > deadline:
                raise RuntimeError("external provider release not received: " + name)
            time.sleep(0.05)
""")

FAKE_CLAUDE = RELEASE_CONTROL + textwrap.dedent("""
    import json, queue, sys, threading, time
    if "--version" in sys.argv:
        print("2.1.300", flush=True)
        raise SystemExit(0)
    if "--output-format" in sys.argv and sys.argv[sys.argv.index("--output-format") + 1] == "json":
        _ = sys.stdin.read()
        print(json.dumps({"type": "result", "subtype": "success", "result": "ok", "total_cost_usd": 0.001}), flush=True)
        raise SystemExit(0)
    if "--input-format" not in sys.argv or "stream-json" not in sys.argv:
        txt = sys.stdin.read()
        print(json.dumps({"type": "system", "subtype": "init", "session_id": "22222222-2222-4222-8222-222222222222"}), flush=True)
        print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Intake checking board..."}]}}), flush=True)
        wait_for_release("intake-release")
        ans = "Handled in parallel intake.\\nDONE: triaged in intake\\nLEFT: nothing\\nNEEDS YOU: nothing\\nGOAL REACHED: yes"
        print(json.dumps({"type": "result", "subtype": "success", "result": ans,
                          "session_id": "22222222-2222-4222-8222-222222222222", "total_cost_usd": 0.01}), flush=True)
        raise SystemExit(0)
    q = queue.Queue()
    def rd():
        for line in sys.stdin:
            if line.strip():
                q.put(json.loads(line))
        q.put(None)
    threading.Thread(target=rd, daemon=True).start()
    print(json.dumps({"type": "system", "subtype": "init", "session_id": "11111111-1111-4111-8111-111111111111"}), flush=True)
    while True:
        m = q.get()
        if m is None:
            break
        print(json.dumps({"type": "user", "isReplay": True, "uuid": m["uuid"], "message": m["message"]}), flush=True)
        txt = m["message"]["content"][0]["text"]
        if "INTAKE run" in txt:
            print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Intake checking board..."}]}}), flush=True)
            wait_for_release("intake-release")
            ans = "Handled in parallel intake.\\nDONE: triaged in intake\\nLEFT: nothing\\nNEEDS YOU: nothing\\nGOAL REACHED: yes"
            print(json.dumps({"type": "result", "subtype": "success", "result": ans,
                              "session_id": "22222222-2222-4222-8222-222222222222",
                              "user_message_uuids": [m["uuid"]], "total_cost_usd": 0.01}), flush=True)
        else:
            print(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "echo main"}}]}}), flush=True)
            wait_for_release("main-release")
            print(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}}), flush=True)
            ans = "Main turn finished.\\nDONE: main work complete\\nLEFT: nothing\\nNEEDS YOU: nothing\\nGOAL REACHED: yes"
            print(json.dumps({"type": "result", "subtype": "success", "result": ans,
                              "session_id": "11111111-1111-4111-8111-111111111111",
                              "user_message_uuids": [m["uuid"]], "total_cost_usd": 0.02}), flush=True)
""")

FAKE_CODEX = RELEASE_CONTROL + textwrap.dedent("""
    import json, re, sys, threading, time
    if "--version" in sys.argv:
        print("codex-cli 99.0.0", flush=True)
        raise SystemExit(0)
    if "app-server" not in sys.argv:
        _ = sys.stdin.read()
        print(json.dumps({"type": "thread.started", "thread_id": "codex-exec-1"}), flush=True)
        print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "DECISION: continue\\nREASON: ok"}}), flush=True)
        print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}), flush=True)
        raise SystemExit(0)
    lock, steers, turn_text, interrupted = threading.Lock(), [], [""], threading.Event()
    def out(o):
        with lock:
            print(json.dumps(o), flush=True)
    def drain_steers():
        while steers:
            s = steers.pop(0)
            m = re.search(r"To your message \\[([^\\]]+)\\]", s)
            mark = f"To your message [{m.group(1)}]:" if m else "To your message:"
            out({"method": "item/completed", "params": {"item": {"type": "agentMessage", "phase": "commentary", "text": f"{mark} Codex steered live reply for {s[-30:]}"}}})
    def run_turn():
        interrupted.clear()
        out({"method": "turn/started", "params": {"turn": {"id": "turn1"}}})
        deadline = time.monotonic() + 45
        quick = "Idle ORCH" in turn_text[0] or "Immediate recovery" in turn_text[0]
        hold_open = "HOLD_OPEN" in turn_text[0]
        while not quick:
            if interrupted.is_set():
                out({"method": "turn/completed", "params": {"turn": {"id": "turn1", "status": "interrupted"}}})
                return
            if not hold_open and released("work-release"):
                break
            if time.monotonic() > deadline:
                raise RuntimeError("external Codex release not received")
            time.sleep(0.05)
            drain_steers()
        drain_steers()
        last_line = [ln.strip() for ln in turn_text[0].splitlines() if ln.strip()][-1] if turn_text[0].strip() else "turn"
        out({"method": "item/completed", "params": {"item": {"type": "agentMessage", "phase": "final_answer",
             "text": f"Codex main complete ({last_line[-50:]}).\\nDONE: codex turn done\\nLEFT: nothing\\nNEEDS YOU: nothing\\nGOAL REACHED: yes"}}})
        out({"method": "turn/completed", "params": {"turn": {"id": "turn1", "status": "completed"}}})
    for line in sys.stdin:
        if not line.strip():
            continue
        m = json.loads(line)
        meth, rid, p = m.get("method"), m.get("id"), m.get("params") or {}
        if meth == "initialize":
            out({"id": rid, "result": {}})
        elif meth == "hooks/list":
            out({"id": rid, "result": {"data": []}})
        elif meth == "thread/start" or meth == "thread/resume":
            out({"id": rid, "result": {"thread": {"id": p.get("threadId") or "codex-thr-1"}}})
        elif meth == "turn/start":
            turn_text[0] = p["input"][0]["text"]
            out({"id": rid, "result": {"turn": {"id": "turn1"}}})
            threading.Thread(target=run_turn, daemon=True).start()
        elif meth == "turn/steer":
            steers.append(p["input"][0]["text"])
            out({"id": rid, "result": {"turnId": p["expectedTurnId"]}})
        elif meth == "turn/interrupt":
            interrupted.set()
            out({"id": rid, "result": {}})
""")

FAKE_AGY = RELEASE_CONTROL + textwrap.dedent("""
    import json, re, sys, time
    if "--version" in sys.argv:
        print("1.5.31", flush=True)
        raise SystemExit(0)
    SID = "a7f4a690-eca0-4553-8c0e-110d96eb6c49"
    print(json.dumps({"event": "init", "conversation_id": SID, "init": {"model": "gemini-4-neon"}}), flush=True)
    for idx, line in enumerate(sys.stdin):
        if not line.strip():
            continue
        m = json.loads(line)
        content = (m.get("message") or {}).get("content") or ""
        if idx == 0:
            print(json.dumps({"event": "step_update", "step_update": {"conversation_id": SID, "step_index": 1, "state": "ACTIVE", "step_type": "tool", "tool_name": "run_command", "tool_info": {"name": "run_command", "parameters": {"CommandLine": "echo agy"}}}}), flush=True)
            wait_for_release("work-release")
            resp = "Agy work finished.\\nDONE: agy built feature\\nLEFT: nothing\\nNEEDS YOU: nothing\\nGOAL REACHED: yes"
            print(json.dumps({"event": "result", "result": {"conversation_id": SID, "status": "SUCCESS", "response": resp, "usage": {"input_tokens": 50, "output_tokens": 20}}}), flush=True)
        else:
            ref = re.search(r"To your message \\[([^\\]]+)\\]", content)
            mark = f"To your message [{ref.group(1)}]:" if ref else "To your message:"
            resp = f"{mark} Antigravity handled steered follow-up."
            print(json.dumps({"event": "result", "result": {"conversation_id": SID, "status": "SUCCESS", "response": resp, "usage": {"input_tokens": 20, "output_tokens": 10}}}), flush=True)
""")

FAKE_PI = RELEASE_CONTROL + textwrap.dedent("""
    import json, os, queue, re, sys, threading, time
    q, steers = queue.Queue(), []
    def out(o):
        print(json.dumps(o), flush=True)
    def rd():
        for line in sys.stdin:
            if not line.strip():
                continue
            m = json.loads(line)
            if m["type"] == "steer":
                steers.append(m["message"])
                out({"id": m.get("id"), "type": "response", "command": "steer", "success": True, "data": {"disposition": "queued"}})
                out({"type": "queue_update", "steering": list(steers), "followUp": []})
            elif m["type"] == "get_state":
                out({"id": m.get("id"), "type": "response", "command": "get_state", "success": True,
                     "data": {"model": {"provider": "openrouter", "id": "deepseek/deepseek-v4.1-flash"}, "thinkingLevel": "high"}})
            else:
                q.put(m)
        q.put(None)
    threading.Thread(target=rd, daemon=True).start()
    m = q.get()
    out({"id": m["id"], "type": "response", "command": "prompt", "success": True, "data": {"disposition": "started"}})
    out({"type": "agent_start", "pid": os.getpid()})
    out({"type": "tool_execution_start", "toolName": "bash", "args": {"command": "echo pi"}})
    wait_for_release("work-release")
    replies = []
    for s in list(steers):
        steers.remove(s)
        out({"type": "queue_update", "steering": list(steers), "followUp": []})
        out({"type": "message_end", "message": {"role": "user", "content": [{"type": "text", "text": s}]}})
        ref = re.search(r"To your message \\[([^\\]]+)\\]", s)
        mark = f"To your message [{ref.group(1)}]:" if ref else "To your message:"
        replies.append(f"{mark} Pi steered live reply.")
    body = "\\n".join(replies + ["DONE: pi work finished", "LEFT: nothing", "NEEDS YOU: nothing", "GOAL REACHED: yes"])
    out({"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": body}], "stopReason": "stop"}})
    out({"type": "agent_end", "messages": []})
    out({"type": "agent_settled", "aborted": False})
    q.get()
""")


@contextmanager
def live_board(tmp_path: Path, engine_settings: dict[str, object]):
    bin_dir = tmp_path / "bin"
    claude_py = bin_dir / "claude_stub.py"
    codex_py = bin_dir / "codex_stub.py"
    agy_py = bin_dir / "agy_stub.py"
    pi_py = bin_dir / "pi_stub.py"
    for p, src in ((claude_py, FAKE_CLAUDE), (codex_py, FAKE_CODEX), (agy_py, FAKE_AGY), (pi_py, FAKE_PI)):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(src, encoding="utf-8")
    claude_exe = _make_stub_exe(bin_dir, "claude", claude_py)
    _make_stub_exe(bin_dir, "codex", codex_py)
    agy_exe = _make_stub_exe(bin_dir, "agy", agy_py)
    pi_exe = _make_stub_exe(bin_dir, "pi", pi_py)

    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    assert port != 7820

    (data / "settings.json").write_text(json.dumps({"ci_watch": False, "settle_routine": False, "default_where": "local", **engine_settings}), encoding="utf-8")
    (data / "policy.json").write_text(json.dumps({"preset": "hands-off"}), encoding="utf-8")
    (data / "authority.md").write_text("Test authority", encoding="utf-8")

    env = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}
    env.update(
        BOARD_PORT=str(port),
        BOARD_DATA=str(data),
        BOARD_SETTINGS=str(data / "settings.json"),
        BOARD_AUTHORITY=str(data / "authority.md"),
        BOARD_POLICY=str(data / "policy.json"),
        BOARD_SELF_UPDATE="0",
        BOARD_CLEANUP="0",
        BOARD_NO_BROWSER="1",
        BOARD_PAGE_FROM_DISK="1",
        BOARD_AUTO_PROVISION_CODEX_CLOUD="0",
        BOARD_CLAUDE=claude_exe,
        BOARD_AGY=agy_exe,
        BOARD_PI=pi_exe,
        FAKE_RELEASE_DIR=str(data),
        PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
    )
    if os.name == "nt":
        # Ensure agents.find_codex() finds our stub codex.exe in bin_dir via LOCALAPPDATA fallback/PATH.
        fake_local = tmp_path / "localapp" / "Programs" / "OpenAI" / "Codex" / "bin"
        fake_local.mkdir(parents=True, exist_ok=True)
        _make_stub_exe(fake_local, "codex", codex_py)
        for h in ("codex-windows-sandbox-setup.exe", "codex-command-runner.exe"):
            (fake_local / h).write_bytes(b"")
        env["LOCALAPPDATA"] = str(tmp_path / "localapp")

    log = data / "server.stderr.log"
    control = data / "fixture-control"
    control.mkdir()
    with log.open("w+", encoding="utf-8") as err, ExitStack() as resources:
        # The real server.py runs below an owned Linux subreaper / Windows Job.
        # Cleanup is bounded and reaps this fixture's descendants even on assertion failure.
        owner = HTTPBoard()
        owner.env, owner.log = env, err
        proc = owner.process(SUPERVISOR, str(ROOT), str(control), control=control, cleanup=resources.callback)
        owner.line(proc)  # real server interpreter PID from the supervisor
        try:
            deadline = time.monotonic() + 20
            while proc.poll() is None and time.monotonic() < deadline:
                try:
                    with closing(HTTPConnection("127.0.0.1", port, timeout=1)) as ready:
                        ready.request("GET", "/api/health")
                        response = ready.getresponse()
                        body = response.read()
                        if response.status == 200:
                            health = json.loads(body)
                            assert health["ok"] and health["port"] == port, health
                            assert health["dataDir"] == data.name, health
                            break
                except (OSError, HTTPException):
                    time.sleep(0.05)
            else:
                raise AssertionError(log.read_text(encoding="utf-8", errors="replace"))
            yield f"http://127.0.0.1:{port}", data, log
        finally:
            for name in ("work-release", "main-release", "intake-release"):
                (data / name).touch()
            # ExitStack invokes actual contained-process cleanup before the log closes.
    err_txt = log.read_text(encoding="utf-8", errors="replace")
    assert "Traceback" not in err_txt, err_txt


def _snap(page, name: str) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / name
    page.screenshot(path=str(path), full_page=False)
    return path


def test_live_concurrency_parallel_intake_and_steering_ui(tmp_path: Path) -> None:
    # 1) Codex ORCH auto-steer + concurrent Antigravity & Pi work threads
    with live_board(tmp_path / "codex-multi", {"agents": "codex", "orch_intake": True}) as (url, data, _log):
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
            ctx = browser.new_context(viewport={"width": 1440, "height": 900})
            page = ctx.new_page()
            console_errors: list[str] = []
            page.on("pageerror", lambda e: console_errors.append(str(e)))
            page.goto(url, wait_until="domcontentloaded")
            expect(page.locator("#rows [data-t='ORCH']")).to_be_visible()

            # Switch panel to Chat mode so we inspect live streaming, steering, and queue controls.
            page.locator("#rows [data-t='ORCH'] .row-name").click()
            if page.locator("#panel-view").get_attribute("aria-pressed") == "true":
                page.locator("#panel-view").click()
            expect(page.locator("#conv")).to_be_visible()

            # Start main Codex ORCH turn and send two concurrent follow-ups while it works.
            page.locator("#msg").fill("Start main Codex orchestration watch")
            page.locator("#orb").click()
            expect(page.locator("#conv")).to_contain_text("running since", timeout=25000)

            page.locator("#msg").fill("Concurrent steer one on Codex")
            page.locator("#msg").press("Enter")
            expect(page.locator("#p-sub")).to_contain_text("sent into the running turn.", timeout=5000)

            page.locator("#msg").fill("Concurrent steer two on Codex")
            page.locator("#msg").press("Enter")
            expect(page.locator("#conv")).to_contain_text("Codex steered live reply", timeout=10000)
            _snap(page, "01_desktop_codex_orch_concurrent_steer.png")

            # Switch to "all" tab so newly created working threads appear immediately in #rows.
            page.locator("[data-f='all']").click()

            # Launch two concurrent work threads (Antigravity + Pi) via API and steer both via UI.
            work_dir = tmp_path / "work"
            work_dir.mkdir(parents=True, exist_ok=True)
            workers = []
            for eng, msg_txt in (("antigravity", "Run Agy concurrent task"), ("pi", "Run Pi concurrent task")):
                resp = page.request.post(
                    f"{url}/api/threads/new",
                    headers={"Origin": url},
                    data={"title": f"{eng} work", "cwd": str(work_dir), "first_message": msg_txt, "engine": eng, "size": "small",
                          "cloud": False},
                )
                assert resp.ok, resp.text()
                tid = resp.json()["thread"]
                page.locator(f"#rows [data-t='{tid}'] .row-name").click()
                page.locator("#msg").fill(f"Follow-up for {eng}")
                page.locator("#msg").press("Enter")
                # Click Send Now (➤) to steer live into the running Agy/Pi thread.
                qnow = page.locator("#conv [data-qnow]").first
                expect(qnow).to_be_visible(timeout=5000)
                with page.expect_response("**/api/send-now") as steered:
                    qnow.click()
                assert steered.value.ok
                assert steered.value.json()["steered"] is True
                workers.append((tid, eng))

            # Real runner acknowledgments must reach canonical SQLite while both
            # provider processes remain busy. No save/flush is called for the test.
            from board.db import SqliteBoardStore
            deadline = time.monotonic() + 8
            while True:
                saved = SqliteBoardStore(data / "board.db").read_state()
                if saved and all(any(m.get("thread") == tid and m.get("text") == f"Follow-up for {eng}"
                                     and m.get("state") == "steered" for m in saved["messages"])
                                 for tid, eng in workers):
                    break
                assert time.monotonic() < deadline, "real runner steering acknowledgments were not persisted"
                time.sleep(0.05)
            assert all(saved["threads"][tid]["run"] == "running" for tid, _ in workers)
            assert saved["threads"]["ORCH"]["run"] == "running"

            page.locator("[data-f='working']").click()
            expect(page.locator("#n-working")).not_to_have_text("0", timeout=5000)
            _snap(page, "02_desktop_working_multithread_agy_pi.png")

            # Mobile viewport check on working concurrency & chat layout
            page.set_viewport_size({"width": 390, "height": 844})
            expect(page.locator("#rows")).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            _snap(page, "03_mobile_working_steering.png")
            page.set_viewport_size({"width": 1440, "height": 900})

            # Only the external paid providers are released; Board handles actual
            # result ingestion, completion and preservation of each steered reply.
            (data / "work-release").touch()
            # Wait for Agy and Pi threads to finish and verify closing report + steered reply both survived.
            page.locator("[data-f='all']").click()
            page.locator("#rows [data-t='T01'] .row-name").click()
            expect(page.locator("#conv")).to_contain_text("Antigravity handled steered follow-up.", timeout=15000)
            expect(page.locator("#conv")).to_contain_text("agy built feature", timeout=15000)
            _snap(page, "04_desktop_agy_steered_and_report_preserved.png")
            page.locator("#rows [data-t='T02'] .row-name").click()
            expect(page.locator("#conv")).to_contain_text("Pi steered live reply.", timeout=15000)
            expect(page.locator("#conv")).to_contain_text("pi work finished")

            assert not console_errors, console_errors
            browser.close()

    # 2) Claude ORCH parallel intake: main finishes BEFORE intake finishes -> intake stays "taken now", NOT "stopped"
    with live_board(tmp_path / "claude-intake", {"agents": "claude", "orch_intake": True}) as (url, data, _log):
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.goto(url, wait_until="domcontentloaded")
            page.locator("#rows [data-t='ORCH'] .row-name").click()
            if page.locator("#panel-view").get_attribute("aria-pressed") == "true":
                page.locator("#panel-view").click()
            expect(page.locator("#conv")).to_be_visible()

            page.locator("#msg").fill("Long main Claude task")
            page.locator("#orb").click()
            expect(page.locator("#conv")).to_contain_text("running since", timeout=20000)

            page.locator("#msg").fill("Parallel intake question during main")
            page.locator("#msg").press("Enter")
            expect(page.locator("#p-sub")).to_contain_text("taken by parallel intake.", timeout=5000)
            expect(page.locator("#conv")).to_contain_text("taken now by the intake run, next to the main run", timeout=8000)

            # Complete the actual main process first while intake is still held
            # at the external provider boundary, independent of browser timing.
            (data / "main-release").touch()
            expect(page.locator("#conv")).to_contain_text("Main turn finished.", timeout=10000)
            intake_row = page.locator("#conv .message.user").filter(has_text="Parallel intake question during main")
            expect(intake_row).not_to_contain_text("stopped")
            _snap(page, "05_desktop_claude_intake_after_main_finishes.png")

            (data / "intake-release").touch()
            expect(page.locator("#conv")).to_contain_text("Handled in parallel intake.", timeout=12000)
            browser.close()


def test_orch_messaging_idle_busy_and_post_stop_all_ui(tmp_path: Path) -> None:
    """Real browser + live server E2E: idle ORCH, busy steered ORCH, and post-stop-all ORCH messaging."""
    with live_board(tmp_path / "orch-stop-all-ui", {"agents": "codex", "orch_intake": False}) as (url, _data, _log):
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
            ctx = browser.new_context(viewport={"width": 1440, "height": 900})
            page = ctx.new_page()
            console_errors: list[str] = []
            page.on("pageerror", lambda e: console_errors.append(str(e)))
            page.on("dialog", lambda d: d.accept())

            page.goto(url, wait_until="domcontentloaded")
            expect(page.locator("#rows [data-t='ORCH']")).to_be_visible()

            # Open ORCH chat view.
            page.locator("#rows [data-t='ORCH'] .row-name").click()
            if page.locator("#panel-view").get_attribute("aria-pressed") == "true":
                page.locator("#panel-view").click()
            expect(page.locator("#conv")).to_be_visible()

            # 1) Idle ORCH: typed message starts immediately and answers.
            page.locator("#msg").fill("Idle ORCH ping")
            page.locator("#orb").click()
            expect(page.locator("#conv")).to_contain_text("Codex main complete (Idle ORCH ping).", timeout=25000)
            expect(page.locator("#orb")).to_have_attribute("data-mode", "play", timeout=15000)
            _snap(page, "06_desktop_orch_idle_replied.png")

            # 2) Busy ORCH + work thread T01 running -> live steer into ORCH, then stop-all via menu.
            work_dir = tmp_path / "work-stop"
            work_dir.mkdir(parents=True, exist_ok=True)
            resp = page.request.post(
                f"{url}/api/threads/new",
                headers={"Origin": url},
                data={"title": "Held worker", "cwd": str(work_dir), "first_message": "HOLD_OPEN worker task", "engine": "codex",
                      "size": "small", "cloud": False},
            )
            assert resp.ok, resp.text()
            work_tid = resp.json()["thread"]

            page.locator("#msg").fill("HOLD_OPEN long orch watch")
            page.locator("#orb").click()
            expect(page.locator("#orb")).to_have_attribute("data-mode", "stop", timeout=20000)
            expect(page.locator("#conv .message.user").filter(has_text="HOLD_OPEN long orch watch")).to_contain_text("running since", timeout=20000)

            # Steer busy ORCH and verify live delivery.
            page.locator("#msg").fill("Busy ORCH steer check")
            page.locator("#msg").press("Enter")
            expect(page.locator("#p-sub")).to_contain_text("sent into the running turn.", timeout=5000)
            expect(page.locator("#conv")).to_contain_text("Codex steered live reply", timeout=15000)

            # Trigger Stop all agents from the settings app (general tab).
            page.locator("#menu-btn").click()
            with page.expect_response(lambda r: r.url.endswith("/api/stop-all") and r.request.method == "POST") as stop_resp:
                page.locator("#settings-stop-all").click()
            assert stop_resp.value.ok, stop_resp.value.text()
            stopped_ids = stop_resp.value.json().get("stopped") or []
            assert "ORCH" in stopped_ids and work_tid in stopped_ids, stopped_ids

            # Wait until ORCH shows stopped state; verify work thread IS held and ORCH is NOT held.
            expect(page.locator("#conv")).to_contain_text("you stopped this run.", timeout=15000)
            state_after_stop = page.request.get(f"{url}/api/state").json()
            assert not state_after_stop["threads"]["ORCH"].get("hold"), state_after_stop["threads"]["ORCH"]
            assert state_after_stop["threads"][work_tid].get("hold", {}).get("stop") is True
            _snap(page, "07_desktop_orch_post_stop_all_unheld.png")

            # 3) Type a fresh message to ORCH right after stop-all: must run immediately and reply!
            page.locator("#msg").fill("Immediate recovery after stop-all")
            page.locator("#orb").click()
            expect(page.locator("#conv")).to_contain_text(
                "Codex main complete (Immediate recovery after stop-all).", timeout=25000
            )
            expect(page.locator("#rows [data-t='ORCH']")).not_to_contain_text("stopping…")
            _snap(page, "08_desktop_orch_recovered_after_stop_all.png")

            # 4) Verify /api/threads/release on ORCH returns 200 (never 400).
            rel = page.request.post(f"{url}/api/threads/release", headers={"Origin": url}, data={"thread": "ORCH"})
            assert rel.status == 200, (rel.status, rel.text())

            # Mobile viewport sanity check (no horizontal overflow, visible chat + composer).
            page.set_viewport_size({"width": 390, "height": 844})
            expect(page.locator("#msg")).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            _snap(page, "09_mobile_orch_recovered_after_stop_all.png")

            assert not console_errors, console_errors
            browser.close()



def test_orb_stops_active_turn_at_desktop_and_phone_widths(tmp_path: Path) -> None:
    import re

    from board.db import SqliteBoardStore

    with live_board(tmp_path / "orb", {"agents": "codex", "orch_intake": False}) as (url, data, _log):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.getenv("BOARD_CHROMIUM"))
            for width, height in ((1440, 900), (390, 844)):
                page = browser.new_page(viewport={"width": width, "height": height})
                page.goto(url, wait_until="domcontentloaded")
                page.locator("#rows [data-t='ORCH'] .row-name").click()
                if page.locator("#panel-view").get_attribute("aria-pressed") == "true":
                    page.locator("#panel-view").click()
                orb = page.locator("#orb")
                message = f"HOLD_OPEN orb check {width}"
                page.locator("#msg").fill(message)
                expect(orb).to_have_attribute("data-mode", "play")
                expect(orb.locator(".orb-dot")).to_have_css("background-color", "rgb(59, 89, 72)")
                expect(orb).to_have_css("border-top-left-radius", re.compile(r"^\d+%$"))
                _snap(page, f"orb-{width}-idle.png")
                orb.click()
                expect(orb).to_have_attribute("data-mode", "stop", timeout=20000)
                turn = page.locator("#conv .message.user").filter(has_text=message)
                expect(turn).to_contain_text("running since", timeout=20000)
                page.mouse.move(0, 0)
                expect(orb).to_have_css("background-color", "rgb(189, 52, 52)")
                expect(orb).to_have_css("border-top-left-radius", "6px")
                _snap(page, f"orb-{width}-running.png")
                stopped = page.get_by_text("you stopped this run.", exact=False)
                previous = stopped.count()
                with page.expect_response("**/api/stop") as stop:
                    orb.click()
                assert stop.value.ok
                expect(stopped).to_have_count(previous + 1, timeout=15000)
                expect(orb).to_have_attribute("data-mode", "play", timeout=15000)
                store = SqliteBoardStore(data / "board.db")
                deadline = time.monotonic() + 15
                while store.read_state()["threads"]["ORCH"]["run"] == "running":
                    assert time.monotonic() < deadline, "ORB stop did not end the active turn"
                    time.sleep(0.1)
                _snap(page, f"orb-{width}-stopped.png")
                page.close()
            browser.close()
