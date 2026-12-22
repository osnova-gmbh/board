"""Behavioral tests for Decisions 3-preset mode, guarded auto-accept, orch_where, and .env precedence."""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

# a board of its own on disk: without it, the import below wrote to the checkout's data folder whenever no earlier
# file in the same pytest batch had set BOARD_DATA (and the suite's temporary-data guard then failed every test)
os.environ["BOARD_DATA"] = tempfile.mkdtemp(prefix="board-decisions-test-")
for _name in list(sys.modules):
    if _name == "board" or _name.startswith("board."):
        del sys.modules[_name]

from board import agents, cloud, config, decisions, events, policy, reviewgate, runsettings, startwhen, store, threads

ROOT = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_tcp(port: int, proc: subprocess.Popen[bytes], log: Path, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while proc.poll() is None and time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.05)
    raise AssertionError(f"server did not start on {port}:\n{log.read_text(errors='replace')}")


def _isolated_board_copy(dst: Path) -> Path:
    """Create a real isolated copy of the working tree so server.py loads dst/.env directly."""
    dst.mkdir(parents=True, exist_ok=True)
    skip = {".env", "board-settings.json", "policy.json", "authority.md"}
    for src in ROOT.iterdir():
        if src.is_file() and src.suffix in (".py", ".ts", ".json", ".md") and src.name not in skip:
            shutil.copy2(src, dst / src.name)
    for folder in ("board", "static", "prompts"):
        shutil.copytree(ROOT / folder, dst / folder, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (dst / "deploy" / "vps").mkdir(parents=True)
    for src in (ROOT / "deploy" / "vps").glob("*.py"):      # policy.py reads the provider CLI's name from its adapter
        shutil.copy2(src, dst / "deploy" / "vps" / src.name)
    return dst


def test_decision_presets_apply_bulk_defaults_and_keep_rules_editable(tmp_path, monkeypatch):
    settings_path = tmp_path / "board-settings.json"
    policy_path = tmp_path / "policy.json"
    monkeypatch.setattr(config, "SETTINGS_FILE", settings_path)
    monkeypatch.setattr(policy, "POLICY_FILE", policy_path)
    monkeypatch.setattr(policy, "FORCED", None)
    monkeypatch.delenv("BOARD_POLICY", raising=False)
    policy._cache.clear()

    assert runsettings.apply_decision_preset("restrict") == ""
    pol = policy.load()
    desc = runsettings.describe()
    assert pol["preset"] == "strict"
    assert pol["tiers"]["merge-pr"] == "user"
    assert pol["tiers"]["push-feature"] == "user"
    assert pol["tiers"]["push-default"] == "user"
    assert pol["tiers"]["external-send"] == "user"
    assert pol["tiers"]["external-ai"] == "user"
    assert pol["tiers"]["deploy-test"] == "user"
    assert pol["tiers"]["close-thread"] == "user"
    assert config.setting("auto_accept_complete", False) is False
    assert config.setting("auto_accept_complete_after_minutes", 0) == 0
    assert config.setting("events", {})["levels"]["soon"]["delay_s"] == 300
    assert desc["decision_preset"] == "restrict"

    assert runsettings.apply_decision_preset("approve") == ""
    pol = policy.load()
    desc = runsettings.describe()
    assert pol["preset"] == "balanced"
    assert pol["tiers"]["merge-pr"] == "orchestrator"
    assert pol["tiers"]["production"] == "user"
    assert pol["tiers"]["close-thread"] == "user"
    assert config.setting("auto_accept_complete", False) is False
    assert config.setting("auto_accept_complete_after_minutes", 0) == 0
    assert config.setting("events", {})["levels"]["soon"]["delay_s"] == 600
    assert desc["decision_preset"] == "approve"

    assert runsettings.apply_decision_preset("yolo") == ""
    pol = policy.load()
    desc = runsettings.describe()
    assert pol["preset"] == "hands-off"
    assert pol["tiers"]["merge-pr"] == "orchestrator"
    assert pol["tiers"]["close-thread"] == "orchestrator"
    assert config.setting("auto_accept_complete", False) is True
    assert config.setting("auto_accept_complete_after_minutes", 0) == 0
    assert desc["decision_preset"] == "yolo"

    # Underlying rules remain individually editable after selecting a preset.
    assert runsettings.save("auto_accept_complete_after_minutes", 60) == ""
    assert policy.save({"classes": {"merge-pr": "user", "close-thread": "orchestrator"}}) == ""
    assert config.setting("auto_accept_complete_after_minutes", 0) == 60
    assert policy.load()["tiers"]["merge-pr"] == "user"
    assert policy.load()["tiers"]["close-thread"] == "orchestrator"

    # Unknown preset is rejected without corrupting files.
    before_settings = settings_path.read_text(encoding="utf-8")
    before_policy = policy_path.read_text(encoding="utf-8")
    assert runsettings.apply_decision_preset("nonexistent")
    assert settings_path.read_text(encoding="utf-8") == before_settings
    assert policy_path.read_text(encoding="utf-8") == before_policy


def _setup_decision_state(tmp_path, monkeypatch, settings_dict):
    data = tmp_path / "data"
    for sub in (data, data / "pending", data / "decisions", data / "logs"):
        sub.mkdir(parents=True, exist_ok=True)
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(json.dumps(settings_dict), encoding="utf-8")
    monkeypatch.setattr(config, "DATA", data)
    monkeypatch.setattr(config, "DECISIONS", data / "decisions")
    monkeypatch.setattr(config, "LOGS", data / "logs")
    monkeypatch.setattr(config, "SETTINGS_FILE", settings_path)
    monkeypatch.setattr(policy, "FORCED", {"preset": "hands-off"})
    monkeypatch.setattr(store, "DECISIONS_LOG", data / "decisions" / "decisions.jsonl")
    monkeypatch.setattr(store, "save_and_push", lambda *a, **kw: None)
    monkeypatch.setattr(store, "procs", {})
    monkeypatch.setattr(reviewgate, "gate", lambda tid, t: {})
    queued = []

    def _fake_enqueue(tid, text, **kw):
        if callable(kw.get("on_admit")):
            kw["on_admit"]()
        queued.append((tid, text, kw))
        return {"id": kw.get("id", "q1")}

    monkeypatch.setattr(threads, "enqueue", _fake_enqueue)
    recorded_events = []
    monkeypatch.setattr(events, "record_event", lambda tid, kind, line, level="": recorded_events.append((tid, kind, line, level)))
    return queued, recorded_events


def test_guarded_auto_accept_refuses_non_empty_left_and_bounces_before_orch(tmp_path, monkeypatch):
    queued, recorded = _setup_decision_state(
        tmp_path, monkeypatch, {"auto_accept_complete": True, "auto_accept_complete_after_minutes": 0}
    )
    answer = (
        "Ran pytest tests/test_settings_sheet.py (6 passed, 0 failed).\n"
        "DONE: implemented feature\n"
        "LEFT: update user docs\n"
        "NEEDS YOU: nothing\n"
        "GOAL REACHED: yes"
    )
    t = {"id": "T1", "title": "Feature", "cwd": str(tmp_path), "status": "working", "driver": "board",
         "run": "idle", "left": "update user docs", "updated": store.now()}
    msg = {"id": "m1", "thread": "T1", "text": "build it", "state": "answered", "answer": answer, "at": store.now()}
    monkeypatch.setattr(store, "state", {"threads": {"T1": t}, "messages": [msg], "permissions": []})

    result = decisions.apply_decision(
        "T1", t, msg, {"done": "implemented feature", "left": "update user docs", "goal_reached": "yes"},
        {"decision": "complete", "reason": "looks done", "options": [], "notify": []}, store.now()
    )
    assert result == "continue"
    assert t["status"] != "done"
    assert not t.get("complete")
    assert queued and queued[0][0] == "T1" and "LEFT" in queued[0][1]
    assert not any(ev[1] == "complete" for ev in recorded)


def test_guarded_auto_accept_refuses_missing_live_verification_and_bounces_to_continue(tmp_path, monkeypatch):
    queued, recorded = _setup_decision_state(
        tmp_path, monkeypatch, {"auto_accept_complete": True, "auto_accept_complete_after_minutes": 0}
    )
    answer = (
        "Edited board/config.py and updated the helper.\n"
        "DONE: edited board/config.py\n"
        "LEFT: nothing\n"
        "NEEDS YOU: nothing\n"
        "GOAL REACHED: yes"
    )
    t = {"id": "T2", "title": "Unverified change", "cwd": str(tmp_path), "status": "working", "driver": "board",
         "run": "idle", "left": "nothing", "updated": store.now()}
    msg = {"id": "m2", "thread": "T2", "text": "edit config", "state": "answered", "answer": answer, "at": store.now()}
    monkeypatch.setattr(store, "state", {"threads": {"T2": t}, "messages": [msg], "permissions": []})

    result = decisions.apply_decision(
        "T2", t, msg, {"done": "edited board/config.py", "left": "nothing", "goal_reached": "yes"},
        {"decision": "complete", "reason": "agent says goal reached", "options": [], "notify": []}, store.now()
    )
    assert result == "continue"
    assert t["status"] != "done"
    assert not t.get("complete")
    assert queued and queued[0][0] == "T2"
    assert "live verification" in queued[0][1].lower()
    assert not any(ev[1] == "complete" for ev in recorded)


def test_guarded_auto_accept_refuses_unmerged_or_red_pr(tmp_path, monkeypatch):
    for pr_state in ({"state": "OPEN", "checks": "green"}, {"state": "OPEN", "checks": "failed"}):
        queued, recorded = _setup_decision_state(
            tmp_path, monkeypatch, {"auto_accept_complete": True, "auto_accept_complete_after_minutes": 0}
        )
        monkeypatch.setattr(startwhen, "pr_info", lambda ref, caller="", st=pr_state: st)
        answer = (
            "Opened PR osnova-gmbh/board#999 and ran pytest (12 passed, 0 failed).\n"
            "DONE: opened PR osnova-gmbh/board#999\n"
            "LEFT: nothing\n"
            "NEEDS YOU: nothing\n"
            "GOAL REACHED: yes"
        )
        t = {"id": "T3", "title": "Open PR", "cwd": str(tmp_path), "status": "working", "driver": "board",
             "run": "idle", "left": "nothing", "updated": store.now()}
        msg = {"id": "m3", "thread": "T3", "text": "ship fix", "state": "answered", "answer": answer, "at": store.now()}
        monkeypatch.setattr(store, "state", {"threads": {"T3": t}, "messages": [msg], "permissions": []})

        result = decisions.apply_decision(
            "T3", t, msg, {"done": "opened PR", "left": "nothing", "goal_reached": "yes"},
            {"decision": "complete", "reason": "done", "options": [], "notify": []}, store.now()
        )
        assert result == "continue"
        assert t["status"] != "done"
        assert not t.get("complete")
        assert queued and queued[0][0] == "T3"
        assert "osnova-gmbh/board#999" in queued[0][1]
        assert not any(ev[1] == "complete" for ev in recorded)


def test_guarded_auto_accept_immediate_yolo_and_delayed_timer(tmp_path, monkeypatch):
    # 1. Immediate YOLO auto-accept when verified complete and LEFT is empty.
    queued, recorded = _setup_decision_state(
        tmp_path, monkeypatch, {"auto_accept_complete": True, "auto_accept_complete_after_minutes": 0}
    )
    verified_answer = (
        "Ran pytest tests/test_settings_sheet.py (6 passed, 0 failed) and verified HTTP 200 on live server.\n"
        "DONE: verified feature live\n"
        "LEFT: nothing\n"
        "NEEDS YOU: nothing\n"
        "GOAL REACHED: yes"
    )
    t = {"id": "T4", "title": "Verified", "cwd": str(tmp_path), "status": "working", "driver": "board",
         "run": "idle", "left": "nothing", "updated": store.now()}
    msg = {"id": "m4", "thread": "T4", "text": "build", "state": "answered", "answer": verified_answer, "at": store.now()}
    monkeypatch.setattr(store, "state", {"threads": {"T4": t}, "messages": [msg], "permissions": []})

    result = decisions.apply_decision(
        "T4", t, msg, {"done": "verified feature live", "left": "nothing", "goal_reached": "yes"},
        {"decision": "complete", "reason": "verified and complete", "options": [], "notify": []}, store.now()
    )
    assert result == "complete"
    assert t["status"] == "done"
    assert t["complete"] is False
    assert t.get("autoAccepted", {}).get("after_minutes") == 0
    assert not queued
    assert not any(ev[1] == "complete" for ev in recorded)

    # 2. Delayed auto-accept (60 minutes): waits before 60m, closes after 60m; still refuses bad threads.
    queued2, _ = _setup_decision_state(
        tmp_path, monkeypatch, {"auto_accept_complete": False, "auto_accept_complete_after_minutes": 60}
    )
    completed_at = "2026-12-15T10:00:00Z"
    t_good = {"id": "T5", "title": "Good", "cwd": str(tmp_path), "status": "need", "complete": True,
              "completedAt": completed_at, "driver": "board", "run": "idle", "left": "nothing", "updated": completed_at}
    m_good = {"id": "m5", "thread": "T5", "text": "work", "state": "answered", "answer": verified_answer, "at": completed_at}
    t_bad = {"id": "T6", "title": "Bad LEFT", "cwd": str(tmp_path), "status": "need", "complete": True,
             "completedAt": completed_at, "driver": "board", "run": "idle", "left": "still need e2e test", "updated": completed_at}
    m_bad = {"id": "m6", "thread": "T6", "text": "work", "state": "answered", "answer": verified_answer, "at": completed_at}
    monkeypatch.setattr(store, "state", {"threads": {"T5": t_good, "T6": t_bad}, "messages": [m_good, m_bad], "permissions": []})

    t0 = store.ts(completed_at)
    assert decisions.auto_accept_due(now_s=t0 + 50 * 60) == []
    assert t_good["status"] == "need"
    assert decisions.auto_accept_due(now_s=t0 + 61 * 60) == ["T5"]
    assert t_good["status"] == "done"
    assert t_good["complete"] is False
    assert t_good["autoAccepted"]["after_minutes"] == 60
    # T6 had non-empty t["left"] -> NEVER auto-accepted, bounced to continue instead!
    assert t_bad["status"] == "need"
    assert t_bad["complete"] is False
    assert queued2 and queued2[0][0] == "T6"


def test_orch_where_is_independent_of_default_where(tmp_path, monkeypatch):
    settings_path = tmp_path / "settings.json"
    monkeypatch.setattr(config, "SETTINGS_FILE", settings_path)
    monkeypatch.setattr(agents, "agents_engine", lambda: "claude")
    assert cloud.default_where() == "cloud"
    assert cloud.orch_where() == "local"

    # Work threads in cloud, ORCH stays local by default.
    orch_stub = {"id": "ORCH", "cwd": str(ROOT), "engine": "claude"}
    assert cloud.orch_place(orch_stub)[0] is False
    assert "orch_where" in cloud.orch_place(orch_stub)[1]

    # Flip independently: work threads local, ORCH cloud.
    assert runsettings.save("default_where", "local") == ""
    assert runsettings.save("orch_where", "cloud") == ""
    assert cloud.default_where() == "local"
    assert cloud.orch_where() == "cloud"
    assert cloud.place(None, str(tmp_path), "claude")[0] is False
    # ORCH in config.HERE has GitHub origin remote and Claude cloud support -> eligible for cloud!
    monkeypatch.setattr(cloud, "repos", lambda t: ["https://github.com/osnova-gmbh/board"])
    assert cloud.orch_place(orch_stub) == (True, "")

    # ensure_orch respects orch_where independently of default_where.
    monkeypatch.setattr(store, "state", {"threads": {}, "messages": [], "permissions": []})
    assert threads.ensure_orch() is True
    assert store.state["threads"]["ORCH"].get("cloud") is True

    # Switching orch_where back to local keeps a fresh ORCH local even with default_where=cloud.
    assert runsettings.save("default_where", "cloud") == ""
    assert runsettings.save("orch_where", "local") == ""
    monkeypatch.setattr(store, "state", {"threads": {}, "messages": [], "permissions": []})
    assert threads.ensure_orch() is True
    assert not store.state["threads"]["ORCH"].get("cloud")


def test_dotenv_parser_and_real_server_startup_precedence(tmp_path):
    # 1. Verify .env.example documents all required variables.
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    for var in ("BOARD_PORT", "BOARD_DATA", "BOARD_SETTINGS", "BOARD_SELF_UPDATE",
                "BOARD_NO_BROWSER", "BOARD_MERGE_QUEUE", "BOARD_TRUNK_DIRECT"):
        assert var in example, f"{var} missing from .env.example"

    # 2. Unit test parser & precedence.
    parsed = config.parse_dotenv(
        "\n# comment\n"
        "export BOARD_PORT=7899  # inline comment\n"
        "BOARD_DATA=\"/tmp/my data\"\n"
        "BOARD_MERGE_QUEUE='trunk-direct' # trailing\n"
        "INVALID-KEY=ignored\n"
    )
    assert parsed == {"BOARD_PORT": "7899", "BOARD_DATA": "/tmp/my data", "BOARD_MERGE_QUEUE": "trunk-direct"}

    dotenv_path = tmp_path / ".env"
    dotenv_path.write_text("BOARD_PORT=7899\nBOARD_MERGE_QUEUE=trunk\nBOARD_TRUNK_DIRECT=1\n", encoding="utf-8")
    fake_env = {"BOARD_PORT": "7901", "BOARD_TRUNK_DIRECT": ""}
    loaded = config.load_dotenv(dotenv_path, environ=fake_env)
    assert fake_env["BOARD_PORT"] == "7901"          # OS env wins over .env
    assert fake_env["BOARD_TRUNK_DIRECT"] == ""      # Explicit empty OS env is not overwritten
    assert fake_env["BOARD_MERGE_QUEUE"] == "trunk"  # .env overrides default when absent
    assert loaded == {"BOARD_MERGE_QUEUE": "trunk"}

    # 3. Real server.py startup precedence against an actual repo-root .env file.
    repo_copy = _isolated_board_copy(tmp_path / "repo")
    port_env = _free_port()
    port_os = _free_port()
    assert port_env != port_os
    data_env = tmp_path / "data_from_dotenv"
    data_os = tmp_path / "data_from_os"
    settings_env = tmp_path / "settings_from_dotenv.json"
    settings_env.write_text(json.dumps({"ci_watch": False, "local_runs_max": 9}), encoding="utf-8")
    (repo_copy / ".env").write_text(
        f"BOARD_PORT={port_env}\n"
        f"BOARD_DATA={data_env}\n"
        f"BOARD_SETTINGS={settings_env}\n"
        f"BOARD_NO_BROWSER=1\n"
        f"BOARD_SELF_UPDATE=0\n"
        f"BOARD_CLEANUP=0\n"
        f"BOARD_MERGE_QUEUE=trunk\n"
        f"BOARD_TRUNK_DIRECT=1\n",
        encoding="utf-8",
    )

    def _fetch_run_settings(port: int) -> dict:
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())
        with opener.open(f"http://127.0.0.1:{port}/", timeout=5) as home:
            assert home.status == 200
        with opener.open(f"http://127.0.0.1:{port}/api/run-settings", timeout=5) as resp:
            assert resp.status == 200
            return json.loads(resp.read().decode("utf-8"))

    base_env = {k: v for k, v in os.environ.items() if not k.upper().startswith("BOARD_")}
    # Case A: No BOARD_* OS env vars -> .env overrides hardcoded defaults.
    log_a = tmp_path / "server_a.log"
    with log_a.open("wb") as err, subprocess.Popen(
        [sys.executable, "-I", "server.py"], cwd=repo_copy, env=base_env, stderr=err
    ) as proc_a:
        try:
            _wait_tcp(port_env, proc_a, log_a)
            body = _fetch_run_settings(port_env)
            assert Path(body["file"]).resolve() == settings_env.resolve()
            items = {it["key"]: it["value"] for g in body["groups"] for it in g["items"]}
            assert items["local_runs_max"] == 9
            assert (data_env / "board.lock").exists()
        finally:
            proc_a.terminate()
            proc_a.wait(timeout=5)

    # Case B: Explicit OS env vars override .env while unset vars still come from .env.
    os_override_env = dict(base_env, BOARD_PORT=str(port_os), BOARD_DATA=str(data_os))
    log_b = tmp_path / "server_b.log"
    with log_b.open("wb") as err, subprocess.Popen(
        [sys.executable, "-I", "server.py"], cwd=repo_copy, env=os_override_env, stderr=err
    ) as proc_b:
        try:
            _wait_tcp(port_os, proc_b, log_b)
            body = _fetch_run_settings(port_os)
            # BOARD_SETTINGS was not in OS env, so it still came from .env!
            assert Path(body["file"]).resolve() == settings_env.resolve()
            assert (data_os / "board.lock").exists()
        finally:
            proc_b.terminate()
            proc_b.wait(timeout=5)

    # 4. Windows-style paths (unquoted and single-quoted) survive parse_dotenv without mangling backslashes.
    win_parsed = config.parse_dotenv(
        "BOARD_DATA=C:\\Users\\person\\temp\\board-data\n"
        "BOARD_SETTINGS='C:\\Program Files\\Board\\board-settings.json'\n"
    )
    assert win_parsed == {
        "BOARD_DATA": "C:\\Users\\person\\temp\\board-data",
        "BOARD_SETTINGS": "C:\\Program Files\\Board\\board-settings.json",
    }


def test_customized_preset_clears_active_highlight(tmp_path, monkeypatch):
    settings_path = tmp_path / "board-settings.json"
    policy_path = tmp_path / "policy.json"
    monkeypatch.setattr(config, "SETTINGS_FILE", settings_path)
    monkeypatch.setattr(policy, "POLICY_FILE", policy_path)
    monkeypatch.setattr(policy, "FORCED", None)
    monkeypatch.delenv("BOARD_POLICY", raising=False)
    policy._cache.clear()

    # Exact YOLO match highlights "yolo".
    assert runsettings.apply_decision_preset("yolo") == ""
    assert runsettings.describe()["decision_preset"] == "yolo"

    # Customizing auto_accept_complete_after_minutes clears the preset highlight immediately.
    assert runsettings.save("auto_accept_complete_after_minutes", 60) == ""
    assert runsettings.describe()["decision_preset"] == ""

    # Restoring it restores "yolo".
    assert runsettings.save("auto_accept_complete_after_minutes", 0) == ""
    assert runsettings.describe()["decision_preset"] == "yolo"

    # Customizing a notification delay clears the preset highlight.
    assert runsettings.save("events.levels.soon.delay_s", 120) == ""
    assert runsettings.describe()["decision_preset"] == ""
    assert runsettings.save("events.levels.soon.delay_s", 600) == ""
    assert runsettings.describe()["decision_preset"] == "yolo"

    # Customizing a single policy class clears the preset highlight.
    assert policy.save({"classes": {"merge-pr": "user", "close-thread": "orchestrator"}}) == ""
    assert runsettings.describe()["decision_preset"] == ""


def test_guard_regressions_left_verification_unknown_pr_and_active_probe(tmp_path, monkeypatch):
    # 1. LEFT guard: prefix "nothing"/"none"/"-" with remaining text MUST NOT be treated as empty!
    for non_empty in (
        "nothing except running the Playwright test",
        "- finish live verification",
        "none of the browser checks have run yet",
        "nothing; still need to merge PR #99",
    ):
        ans = f"Ran pytest (4 passed, 0 failed).\nDONE: work\nLEFT: {non_empty}\nNEEDS YOU: nothing\nGOAL REACHED: yes"
        assert decisions.has_non_empty_left({"left": ""}, ans) == non_empty
    for truly_empty in ("", "nothing", "none.", "-", "N/A", "Nothing left."):
        ans = f"DONE: work\nLEFT: {truly_empty}\nNEEDS YOU: nothing\nGOAL REACHED: yes"
        assert decisions.has_non_empty_left({"left": ""}, ans) == ""

    # 2. Verification guard: bare tool names, failed runs, mixed pass+fail/unrun, zero/partial counts, and
    #    code-edit/hypothetical prose MUST fail!
    for unverified in (
        "Edited tests/test_foo.py to add a pytest case.",
        "Updated ruff and mypy configuration files.",
        "Added a Playwright spec in tests/browser/test_ui_e2e.py.",
        "Ran pytest: 2 failed, 1 passed.",
        "Ran pytest (5 passed). mypy failed with 3 errors.",
        "Fixed the earlier failing test, but 2 tests failed.",
        "Ran pytest (6 passed, 0 failed). Did not run Playwright tests.",
        "Ran pytest (6 passed, 0 failed). Live verification failed.",
        "Ran pytest (6 passed, 0 failed). Verification failed.",
        "Ran pytest (6 passed, 0 failed). Browser verification failed.",
        "Ran pytest (6 passed, 0 failed). Live verification did not pass.",
        "Ran pytest (6 passed, 0 failed). Missing live verification.",
        "Ran pytest (6 passed, 0 failed). Live verification is missing.",
        "Ran pytest (6 passed, 0 failed). No live verification was performed.",
        "Ran pytest (6 passed, 0 failed). Without live verification.",
        "Ran pytest (6 passed, 0 failed). Live server failed to start.",
        "Ran ruff (no issues found); skipped pytest.",
        "Unit tests passed (10 passed). Live browser verification was skipped.",
        "pytest exited with code 1.",
        "0 tests passed, 0 failed.",
        "collected 0 items",
        "1/3 tests passed.",
        "0/0 checks passed.",
        "Updated the handler to return HTTP 200.",
        "Updated the script to exit with code 0.",
        "Added an assertion expecting 0 failed items.",
        "Assuming pytest passes, we are ready.",
        "Should return HTTP 200.",
        "Will run playwright tests after merge.",
        "Skipped running pytest because of timeout.",
    ):
        assert decisions.has_live_verification_proof(unverified) is False, f"unexpectedly accepted: {unverified!r}"
    for verified in (
        "Ran pytest tests/test_foo.py (6 passed, 0 failed).",
        "mypy: no issues found in 104 source files.",
        "Verified live in browser with Playwright and confirmed HTTP 200.",
        "Started a live server and verified HTTP 200.",
        "9/9 checks passed.",
        "Fixed the earlier failing test; pytest now passed (12 passed, 0 failed).",
    ):
        assert decisions.has_live_verification_proof(verified) is True, f"unexpectedly rejected: {verified!r}"

    # 3. Unknown-PR guard: pr_info returning None MUST fail closed (never silently pass).
    _setup_decision_state(tmp_path, monkeypatch, {"auto_accept_complete": True, "auto_accept_complete_after_minutes": 0})
    monkeypatch.setattr(startwhen, "pr_info", lambda ref, caller="": None)
    t_pr = {"id": "TU1", "title": "Unknown PR", "cwd": str(tmp_path), "status": "working", "driver": "board",
            "run": "idle", "left": "nothing", "updated": store.now()}
    pr_answer = (
        "Opened osnova-gmbh/board#888 and ran pytest (10 passed, 0 failed).\n"
        "DONE: opened osnova-gmbh/board#888\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"
    )
    monkeypatch.setattr(store, "state", {"threads": {"TU1": t_pr}, "messages": [], "permissions": []})
    code, why = decisions.auto_accept_guard_violation("TU1", t_pr, pr_answer)
    assert code == "pr_unknown" and "osnova-gmbh/board#888" in why

    # Mixed resolved + unresolved bare PR (in a non-git folder): a merged resolved PR MUST NOT bypass an unresolved bare PR!
    monkeypatch.setattr(startwhen, "pr_info", lambda ref, caller="": {"state": "MERGED", "checks": "green"})
    mixed_pr_ans = (
        "Merged osnova-gmbh/board#575 and opened PR #999; ran pytest (10 passed, 0 failed).\n"
        "DONE: opened PR #999\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"
    )
    code, why = decisions.auto_accept_guard_violation("TU1", t_pr, mixed_pr_ans)
    assert code == "pr_unknown" and "#999" in why

    # Multiple PRs where an earlier one is still OPEN and a later one is MERGED must still block.
    def _multi_pr(ref, caller=""):
        return {"state": "OPEN", "checks": "green"} if ref.endswith("#701") else {"state": "MERGED", "checks": "green"}

    monkeypatch.setattr(startwhen, "pr_info", _multi_pr)
    multi_ans = (
        "Opened osnova-gmbh/board#701 (based on osnova-gmbh/board#575) and ran pytest (10 passed, 0 failed).\n"
        "DONE: done\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"
    )
    code, why = decisions.auto_accept_guard_violation("TU1", t_pr, multi_ans)
    assert code == "pr_unmerged" and "#701" in why

    # 4. Active-probe guard: open probe blocks auto_accept_guard_violation, immediate YOLO, and delayed watcher.
    queued, _ = _setup_decision_state(
        tmp_path, monkeypatch, {"auto_accept_complete": True, "auto_accept_complete_after_minutes": 0}
    )
    verified_answer = (
        "Ran pytest tests/test_settings_sheet.py (6 passed, 0 failed).\n"
        "DONE: verified\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"
    )
    completed_at = "2026-12-15T10:00:00Z"
    t_parent = {"id": "TP1", "title": "Parent", "cwd": str(tmp_path), "status": "working", "driver": "board",
                "run": "idle", "left": "nothing", "waitingProbe": "P1", "updated": completed_at}
    t_probe = {"id": "P1", "kind": "probe", "spawned_by": "TP1", "status": "working", "probeDone": False}
    m_parent = {"id": "mp1", "thread": "TP1", "text": "work", "state": "answered", "answer": verified_answer, "at": completed_at}
    monkeypatch.setattr(store, "state", {"threads": {"TP1": t_parent, "P1": t_probe}, "messages": [m_parent], "permissions": []})

    assert decisions.auto_accept_guard_violation("TP1", t_parent, verified_answer)[0] == "active_probe"
    res = decisions.apply_decision(
        "TP1", t_parent, m_parent, {"done": "verified", "left": "nothing", "goal_reached": "yes"},
        {"decision": "complete", "reason": "verified", "options": [], "notify": []}, store.now()
    )
    assert res == "complete"
    assert t_parent["status"] != "done"
    assert not t_parent.get("autoAccepted")
    assert not queued  # Active probe defers auto-accept without spuriously bouncing the parent.

    # Delayed watcher also refuses to auto-accept while probe P1 is still open.
    t_parent.update(status="need", complete=True, completedAt=completed_at, updated=completed_at)
    assert decisions.auto_accept_due(now_s=store.ts(completed_at) + 3600) == []
    assert t_parent["status"] == "need"
    assert not queued

    # Once probe finishes, guarded auto-accept closes TP1 cleanly.
    t_probe["probeDone"] = True
    t_parent.pop("waitingProbe", None)
    assert decisions.auto_accept_due(now_s=store.ts(completed_at) + 3600) == ["TP1"]
    assert t_parent["status"] == "done"


def test_real_persistence_and_bounce_through_disk_state(tmp_path, monkeypatch):
    """Exercise real threads.enqueue, real store.save_and_push, SQLite/state.json persistence, and decisions.jsonl."""
    from board import runs as board_runs

    data = tmp_path / "data"
    for sub in (data, data / "pending", data / "decisions", data / "logs"):
        sub.mkdir(parents=True, exist_ok=True)
    settings_path = tmp_path / "board-settings.json"
    settings_path.write_text(json.dumps({"auto_accept_complete": True, "auto_accept_complete_after_minutes": 0}),
                             encoding="utf-8")
    monkeypatch.setattr(config, "DATA", data)
    monkeypatch.setattr(config, "STATE_FILE", data / "state.json")
    monkeypatch.setattr(config, "DECISIONS", data / "decisions")
    monkeypatch.setattr(config, "LOGS", data / "logs")
    monkeypatch.setattr(config, "SETTINGS_FILE", settings_path)
    monkeypatch.setattr(policy, "FORCED", {"preset": "hands-off"})
    monkeypatch.setattr(store, "DECISIONS_LOG", data / "decisions" / "decisions.jsonl")
    monkeypatch.setattr(store, "procs", {})
    monkeypatch.setattr(reviewgate, "gate", lambda tid, t: {})
    # Isolate only subprocess launch so real enqueue + real disk persistence execute end-to-end.
    started: list[tuple[str, str]] = []
    monkeypatch.setattr(board_runs, "start_run", lambda tid, msg: started.append((tid, msg["id"])))

    # 1. Immediate YOLO auto-accept persists status=done + autoAccepted to disk and decisions.jsonl.
    verified_ans = (
        "Ran pytest tests/test_a.py (8 passed, 0 failed) and verified HTTP 200 on live server.\n"
        "DONE: verified\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"
    )
    t_yolo = {"id": "TY1", "title": "Immediate YOLO", "cwd": str(tmp_path), "status": "working", "driver": "board",
              "run": "idle", "left": "nothing", "updated": store.now()}
    m_yolo = {"id": "my1", "thread": "TY1", "text": "ship", "state": "answered", "answer": verified_ans, "at": store.now()}
    monkeypatch.setattr(store, "state", {"threads": {"TY1": t_yolo}, "messages": [m_yolo], "permissions": []})
    store.save_and_push()

    yolo_outcome = decisions.apply_decision(
        "TY1", t_yolo, m_yolo, {"done": "verified", "left": "nothing", "goal_reached": "yes"},
        {"decision": "complete", "reason": "verified", "options": [], "notify": []}, store.now()
    )
    assert yolo_outcome == "complete"
    reloaded_yolo = store.load()
    assert reloaded_yolo["threads"]["TY1"]["status"] == "done"
    assert reloaded_yolo["threads"]["TY1"]["complete"] is False
    assert reloaded_yolo["threads"]["TY1"]["autoAccepted"]["after_minutes"] == 0
    assert "completedAt" not in reloaded_yolo["threads"]["TY1"]
    assert not started
    dec_yolo = [json.loads(line) for line in store.DECISIONS_LOG.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(d.get("thread") == "TY1" and d.get("decision") == "auto-accept" and d.get("after_minutes") == 0 for d in dec_yolo)

    # 2. apply_decision bounce with non-empty LEFT, mixed unresolved PR, and failed/missing live verification persists to disk.
    monkeypatch.setattr(startwhen, "pr_info", lambda ref, caller="": {"state": "MERGED", "checks": "green"})
    bad_ans = (
        "Ran pytest (3 passed, 0 failed).\n"
        "DONE: wrote code\n"
        "LEFT: nothing except live browser verification\n"
        "NEEDS YOU: nothing\n"
        "GOAL REACHED: yes"
    )
    mixed_pr_ans = (
        "Merged osnova-gmbh/board#575 and opened PR #999; ran pytest (4 passed, 0 failed).\n"
        "DONE: opened PR #999\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"
    )
    failed_live_ans = (
        "Ran pytest (6 passed, 0 failed). Live verification failed.\n"
        "DONE: ran unit tests\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"
    )
    missing_live_ans = (
        "Ran pytest (6 passed, 0 failed). Missing live verification.\n"
        "DONE: ran unit tests\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"
    )
    t_bounce = {"id": "TB1", "title": "Bounce persist", "cwd": str(tmp_path), "status": "working", "driver": "board",
                "run": "idle", "left": "nothing except live browser verification", "updated": store.now()}
    t_mixed = {"id": "TB2", "title": "Mixed PR bounce", "cwd": str(tmp_path), "status": "working", "driver": "board",
               "run": "idle", "left": "nothing", "updated": store.now()}
    t_failed_live = {"id": "TB3", "title": "Failed live verif", "cwd": str(tmp_path), "status": "working",
                     "driver": "board", "run": "idle", "left": "nothing", "updated": store.now()}
    t_missing_live = {"id": "TB4", "title": "Missing live verif", "cwd": str(tmp_path), "status": "working",
                      "driver": "board", "run": "idle", "left": "nothing", "updated": store.now()}
    m_bounce = {"id": "mb1", "thread": "TB1", "text": "build", "state": "answered", "answer": bad_ans, "at": store.now()}
    m_mixed = {"id": "mb2", "thread": "TB2", "text": "ship", "state": "answered", "answer": mixed_pr_ans, "at": store.now()}
    m_failed_live = {"id": "mb3", "thread": "TB3", "text": "verify", "state": "answered", "answer": failed_live_ans, "at": store.now()}
    m_missing_live = {"id": "mb4", "thread": "TB4", "text": "verify", "state": "answered", "answer": missing_live_ans, "at": store.now()}
    monkeypatch.setattr(store, "state", {"threads": {"TB1": t_bounce, "TB2": t_mixed, "TB3": t_failed_live, "TB4": t_missing_live},
                                         "messages": [m_bounce, m_mixed, m_failed_live, m_missing_live], "permissions": []})
    store.save_and_push()

    assert decisions.apply_decision(
        "TB1", t_bounce, m_bounce,
        {"done": "wrote code", "left": "nothing except live browser verification", "goal_reached": "yes"},
        {"decision": "complete", "reason": "done", "options": [], "notify": []}, store.now()
    ) == "continue"
    assert decisions.apply_decision(
        "TB2", t_mixed, m_mixed,
        {"done": "opened PR #999", "left": "nothing", "goal_reached": "yes"},
        {"decision": "complete", "reason": "done", "options": [], "notify": []}, store.now()
    ) == "continue"
    assert decisions.apply_decision(
        "TB3", t_failed_live, m_failed_live,
        {"done": "ran unit tests", "left": "nothing", "goal_reached": "yes"},
        {"decision": "complete", "reason": "done", "options": [], "notify": []}, store.now()
    ) == "continue"
    assert decisions.apply_decision(
        "TB4", t_missing_live, m_missing_live,
        {"done": "ran unit tests", "left": "nothing", "goal_reached": "yes"},
        {"decision": "complete", "reason": "done", "options": [], "notify": []}, store.now()
    ) == "continue"

    reloaded = store.load()
    for tid in ("TB1", "TB2", "TB3", "TB4"):
        assert reloaded["threads"][tid]["status"] != "done" and not reloaded["threads"][tid].get("complete")
    tb1_msgs = [m for m in reloaded["messages"] if m["thread"] == "TB1" and m["id"] != "mb1"]
    tb2_msgs = [m for m in reloaded["messages"] if m["thread"] == "TB2" and m["id"] != "mb2"]
    tb3_msgs = [m for m in reloaded["messages"] if m["thread"] == "TB3" and m["id"] != "mb3"]
    tb4_msgs = [m for m in reloaded["messages"] if m["thread"] == "TB4" and m["id"] != "mb4"]
    assert len(tb1_msgs) == 1 and "LEFT" in tb1_msgs[0]["text"] and tb1_msgs[0]["state"] == "queued"
    assert len(tb2_msgs) == 1 and "#999" in tb2_msgs[0]["text"] and tb2_msgs[0]["state"] == "queued"
    assert len(tb3_msgs) == 1 and "live verification" in tb3_msgs[0]["text"].lower() and tb3_msgs[0]["state"] == "queued"
    assert len(tb4_msgs) == 1 and "live verification" in tb4_msgs[0]["text"].lower() and tb4_msgs[0]["state"] == "queued"
    assert started == [("TB1", tb1_msgs[0]["id"]), ("TB2", tb2_msgs[0]["id"]),
                       ("TB3", tb3_msgs[0]["id"]), ("TB4", tb4_msgs[0]["id"])]
    dec_lines = [json.loads(line) for line in store.DECISIONS_LOG.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(d.get("thread") == "TB1" and d.get("decision") == "continue" and "left" in d.get("reason", "").lower() for d in dec_lines)
    assert any(d.get("thread") == "TB2" and d.get("decision") == "continue" and "pr_unknown" in d.get("reason", "").lower() for d in dec_lines)
    assert any(d.get("thread") == "TB3" and d.get("decision") == "continue" and "unverified" in d.get("reason", "").lower() for d in dec_lines)
    assert any(d.get("thread") == "TB4" and d.get("decision") == "continue" and "unverified" in d.get("reason", "").lower() for d in dec_lines)

    # 3. End-to-end delayed auto-accept persistence: apply_decision persists complete+completedAt, early tick waits,
    #    due tick closes verified TD1 and bounces unverified TD2, all verified from disk reload.
    settings_path.write_text(json.dumps({"auto_accept_complete": False, "auto_accept_complete_after_minutes": 30}),
                             encoding="utf-8")
    started.clear()
    t_ok = {"id": "TD1", "title": "Delayed OK", "cwd": str(tmp_path), "status": "working", "driver": "board",
            "run": "idle", "left": "nothing", "updated": store.now()}
    m_ok = {"id": "md1", "thread": "TD1", "text": "go", "state": "answered", "answer": verified_ans, "at": store.now()}
    completed_at = "2026-12-15T10:00:00Z"
    unver_ans = "Updated handler to return HTTP 200.\nDONE: updated\nLEFT: nothing\nNEEDS YOU: nothing\nGOAL REACHED: yes"
    t_fail = {"id": "TD2", "title": "Unverified", "cwd": str(tmp_path), "status": "need", "complete": True,
              "completedAt": completed_at, "driver": "board", "run": "idle", "left": "nothing", "updated": completed_at}
    m_fail = {"id": "md2", "thread": "TD2", "text": "go", "state": "answered", "answer": unver_ans, "at": completed_at}
    monkeypatch.setattr(store, "state", {"threads": {"TD1": t_ok, "TD2": t_fail}, "messages": [m_ok, m_fail], "permissions": []})
    store.save_and_push()

    assert decisions.apply_decision(
        "TD1", t_ok, m_ok, {"done": "verified", "left": "nothing", "goal_reached": "yes"},
        {"decision": "complete", "reason": "verified", "options": [], "notify": []}, store.now()
    ) == "complete"
    reloaded_waiting = store.load()
    assert reloaded_waiting["threads"]["TD1"]["status"] == "need"
    assert reloaded_waiting["threads"]["TD1"]["complete"] is True
    td1_completed_at = reloaded_waiting["threads"]["TD1"]["completedAt"]
    assert td1_completed_at
    # Reload disk state back into store.state to prove timer survives restart/reload.
    monkeypatch.setattr(store, "state", reloaded_waiting)
    td1_ts = store.ts(td1_completed_at)
    assert decisions.auto_accept_due(now_s=td1_ts + 20 * 60) == []
    assert store.load()["threads"]["TD1"]["status"] == "need"

    # Once delay elapses, TD1 auto-accepts and TD2 bounces; both persist cleanly to disk.
    accepted = decisions.auto_accept_due(now_s=max(td1_ts, store.ts(completed_at)) + 31 * 60)
    assert accepted == ["TD1"]

    reloaded2 = store.load()
    assert reloaded2["threads"]["TD1"]["status"] == "done"
    assert reloaded2["threads"]["TD1"]["complete"] is False
    assert reloaded2["threads"]["TD1"]["autoAccepted"]["after_minutes"] == 30
    assert reloaded2["threads"]["TD2"]["status"] != "done"
    assert reloaded2["threads"]["TD2"]["complete"] is False
    td2_bounced = [m for m in reloaded2["messages"] if m["thread"] == "TD2" and m["id"] != "md2"]
    assert len(td2_bounced) == 1 and "live verification" in td2_bounced[0]["text"].lower()
    assert started == [("TD2", td2_bounced[0]["id"])]
    dec_lines2 = [json.loads(line) for line in store.DECISIONS_LOG.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert any(d.get("thread") == "TD1" and d.get("decision") == "auto-accept" and d.get("after_minutes") == 30 for d in dec_lines2)
    assert any(d.get("thread") == "TD2" and d.get("decision") == "auto-accept-refused" and d.get("code") == "unverified" for d in dec_lines2)
