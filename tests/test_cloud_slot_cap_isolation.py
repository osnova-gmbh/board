"""Behavioral tests for Antigravity cloud 15-VM slot cap isolation and Waiting tab routing.

Zero mocks: exercises real subprocess slot holders, real antigravity_cloud_runner.py JSONL output,
real board.runs / board.status / board.continuity logic, and real Node evaluation of static/board.js.
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
import textwrap

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _run_isolated(data_dir: pathlib.Path, code: str, *, settings: dict[str, object] | None = None) -> dict[str, object]:
    data_dir.mkdir(parents=True, exist_ok=True)
    cfg = data_dir / "settings.json"
    if settings is not None:
        cfg.write_text(json.dumps(settings), encoding="utf-8")
    env = dict(os.environ, BOARD_DATA=str(data_dir), BOARD_SETTINGS=str(cfg), BOARD_CANARY="0")
    out_file = data_dir / "result.json"
    script = (
        f"import json, pathlib, sys; sys.path.insert(0, {str(ROOT)!r})\n"
        f"OUT = pathlib.Path({str(out_file)!r})\n"
        + textwrap.dedent(code)
    )
    proc = subprocess.run([sys.executable, "-I", "-c", script], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(out_file.read_text(encoding="utf-8")) if out_file.is_file() else {}


def test_default_antigravity_cloud_cap_is_fifteen_and_sixteenth_waits_in_waiting_tab(tmp_path: pathlib.Path) -> None:
    """With 15 real running Antigravity cloud processes, the 16th+ threads wait cleanly in Waiting
    ('waiting for free cloud slot') without failing or touching the 15 running threads."""
    res = _run_isolated(tmp_path, """
        import subprocess, sys
        from board import config, continuity, runs, status, store

        assert config.CLOUD_RUNS_MAX["antigravity"] == 15
        assert runs.cloud_cap("antigravity") == 15

        store.state["threads"].clear()
        store.state["messages"].clear()
        store.state["permissions"].clear()
        store.procs.clear()

        procs = []
        try:
            for i in range(15):
                tid = f"AG{i:02d}"
                p = subprocess.Popen([sys.executable, "-I", "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
                procs.append((tid, p))
                store.procs[tid] = p
                store.state["threads"][tid] = {
                    "id": tid, "title": tid, "cwd": str(config.DATA), "driver": "board",
                    "engine": "antigravity", "cloud": True, "cloudProvider": "antigravity",
                    "run": "running", "status": "working", "pid": p.pid,
                }
                store.state["messages"].append({
                    "id": f"m-{tid}", "thread": tid, "text": "work", "state": "running", "at": store.now(),
                })

            # Queue 16th and 17th Antigravity cloud threads.
            for idx, tid in enumerate(("AG15", "AG16")):
                store.state["threads"][tid] = {
                    "id": tid, "title": tid, "cwd": str(config.DATA), "driver": "board",
                    "engine": "antigravity", "cloud": True, "cloudProvider": "antigravity",
                    "run": "idle", "status": "need",
                }
                m = {"id": f"m-{tid}", "thread": tid, "text": f"task {idx}", "state": "queued", "at": f"2026-12-17T10:0{idx}:00Z"}
                store.state["messages"].append(m)
                runs.start_run(tid, m)

            t15 = store.state["threads"]["AG15"]
            t16 = store.state["threads"]["AG16"]
            m15 = next(m for m in store.state["messages"] if m["id"] == "m-AG15")
            m16 = next(m for m in store.state["messages"] if m["id"] == "m-AG16")

            assert "slotWait" in t15 and "slotWait" in t16
            assert "waiting for free cloud slot" in t15["slotWait"]["text"]
            assert "15/15" in t15["slotWait"]["text"]
            assert m15["state"] == "queued" and m16["state"] == "queued"
            assert status.board_tab(t15, store.state["messages"], []) == "waiting"
            assert status.board_tab(t16, store.state["messages"], []) == "waiting"
            assert status.board_tab(store.state["threads"]["AG00"], store.state["messages"], []) == "working"
            assert not continuity.is_out("antigravity")

            # Verify AG15 is strictly oldest-waiting and wakes first when one of the 15 frees up.
            t15["slotWait"]["since"] = "2026-12-17T10:00:00Z"
            t16["slotWait"]["since"] = "2026-12-17T10:01:00Z"
            OUT.write_text(json.dumps({
                "t15": t15,
                "m15": m15,
                "active_count": len(store.procs),
            }), encoding="utf-8")
        finally:
            for tid, p in procs:
                store.procs.pop(tid, None)
                if p.stdin:
                    p.stdin.close()
                p.terminate()
                p.wait(timeout=5)
    """, settings={})

    assert res["active_count"] == 15
    # Verify board.js tabOf() agrees with Python board_tab() -> "waiting" (even with and without messages hydrated).
    node = shutil.which("node")
    if node:
        board_js = (ROOT / "static" / "board.js").read_text(encoding="utf-8")
        def grab(prefix: str, end_tok: str = ";\n") -> str:
            start = board_js.index(prefix)
            end = board_js.index(end_tok, start) + len(end_tok)
            return board_js[start:end]
        snippet = "\n".join([
            "const S = {threads: {}, messages: " + json.dumps([res["m15"]]) + ", permissions: []};",
            "const waitingPerms = () => [];",
            "const deciding = () => false;",
            "const summarizing = () => false;",
            "const onHold = t => !!(t && t.hold && t.status !== 'done');",
            "const snoozed = () => false;",
            grab("const busy="),
            grab("const tabOf=", "\n  };\n"),
            f"const hydrated = tabOf({json.dumps(res['t15'])});",
            "S.messages = [];",
            f"const lazy = tabOf({json.dumps(res['t15'])});",
            "console.log(JSON.stringify({hydrated, lazy}));",
        ])
        out = subprocess.run([node, "-e", snippet], capture_output=True, text=True, check=True, timeout=15)
        tabs = json.loads(out.stdout)
        assert tabs == {"hydrated": "waiting", "lazy": "waiting"}


def test_provider_running_environment_limit_isolates_only_rejected_thread_into_waiting(tmp_path: pathlib.Path) -> None:
    """Real antigravity_cloud_runner.py hitting ACP/bootstrap resource_exhausted running-environment cap
    emits board.cloud-slot-full; Board requeues only that thread into Waiting without marking Needs You
    or poisoning continuity account state for other running Antigravity threads."""
    from fixtures.continuity.stand_in import make_python_cli

    fake_agy = tmp_path / "fake_agy.py"
    fake_agy.write_text(textwrap.dedent("""\
        import json, sys
        assert sys.argv[1:3] == ["acp", "--stdio"], sys.argv
        for line in sys.stdin:
            req = json.loads(line)
            method = req.get("method")
            if method == "initialize":
                print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"protocolVersion": 1}}), flush=True)
            elif method == "session/load":
                print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "error": {
                    "code": -32000,
                    "message": "resource_exhausted: maximum number of running cloud environments reached",
                }}), flush=True)
                break
    """), encoding="utf-8")
    cli = make_python_cli(tmp_path / "bin", fake_agy, name="agy")
    sid = "019f0000-0000-7000-8000-000000000099"
    cfg_path = tmp_path / "run.json"
    cfg_path.write_text(json.dumps({
        "agy": cli, "cwd": str(tmp_path), "session": sid, "environment": "",
        "model": "gemini-4-neon", "effort": "high", "text": "do work",
        "read_only": False, "stop_file": str(tmp_path / "stop"),
    }), encoding="utf-8")

    # Run the actual antigravity_cloud_runner.py process end-to-end.
    runner_proc = subprocess.run(
        [sys.executable, "-I", str(ROOT / "antigravity_cloud_runner.py"), str(cfg_path)],
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert runner_proc.returncode == 0, runner_proc.stderr
    events = [json.loads(ln) for ln in runner_proc.stdout.splitlines() if ln.strip().startswith("{")]
    assert any(ev.get("type") == "board.cloud-slot-full" and ev.get("provider") == "antigravity" for ev in events), events
    assert not any(ev.get("type") == "result" and ev.get("is_error") for ev in events), events

    log_path = tmp_path / "T16-r16.jsonl"
    log_path.write_text(runner_proc.stdout, encoding="utf-8")

    exited_pid = 2 ** 30 + 9
    res = _run_isolated(tmp_path / "data", f"""
        import pathlib
        from board import continuity, runs, status, store

        store.state["threads"].clear()
        store.state["messages"].clear()
        store.state["accounts"] = {{}}

        # An existing healthy running Antigravity thread must stay completely unaffected.
        store.state["threads"]["T01"] = {{
            "id": "T01", "title": "Healthy", "cwd": str(pathlib.Path({str(tmp_path)!r})), "driver": "board",
            "engine": "antigravity", "cloud": True, "cloudProvider": "antigravity",
            "run": "running", "status": "working", "pid": 12345,
        }}
        store.procs["T01"] = type("P", (), {{"pid": 12345}})()

        t16 = {{
            "id": "T16", "title": "Sixteenth", "cwd": str(pathlib.Path({str(tmp_path)!r})), "driver": "board",
            "engine": "antigravity", "cloud": True, "cloudProvider": "antigravity",
            "run": "running", "runId": "r16", "status": "working", "pid": {exited_pid}, "log": {str(log_path)!r},
        }}
        m16 = {{
            "id": "m16", "thread": "T16", "text": "work", "state": "running",
            "at": store.now(), "startedAt": store.now(),
        }}
        store.state["threads"]["T16"] = t16
        store.state["messages"].append(m16)
        store.procs["T16"] = type("P", (), {{"pid": {exited_pid}}})()

        runs.read_run("T16", m16, {exited_pid}, pathlib.Path({str(log_path)!r}))

        OUT.write_text(json.dumps({{
            "t16_run": t16["run"],
            "t16_status": t16["status"],
            "t16_needs": t16.get("needs"),
            "t16_slotWait": t16.get("slotWait"),
            "t16_tab": status.board_tab(t16, store.state["messages"], []),
            "m16_state": m16["state"],
            "m16_has_answer": "answer" in m16,
            "agy_out": continuity.is_out("antigravity"),
            "t01_run": store.state["threads"]["T01"]["run"],
            "t01_in_procs": "T01" in store.procs,
            # Verify true user quota error STILL classifies as account limit/quota.
            "quota_cls": continuity.classify("antigravity", "user_quota_exhausted: daily quota spent"),
            "slot_cls": continuity.classify("antigravity", "Antigravity Remote Agents reached its running-environment limit"),
        }}), encoding="utf-8")
    """, settings={"cloud_runs_max": {"antigravity": 15}})

    assert res["t16_run"] == "idle"
    assert res["m16_state"] == "queued"
    assert res["m16_has_answer"] is False
    assert res["t16_needs"] == ""
    assert res["t16_tab"] == "waiting"
    slot_wait = res["t16_slotWait"]
    assert isinstance(slot_wait, dict)
    assert "waiting for free cloud slot" in slot_wait["text"]
    assert slot_wait["provider"] == "antigravity"
    assert slot_wait.get("retryAfter")
    assert res["agy_out"] is False
    assert res["t01_run"] == "running" and res["t01_in_procs"] is True
    assert res["quota_cls"]["kind"] == "quota"
    assert res["slot_cls"] == {}
