"""Settings behavior through real persistence, ledger files and routing calls."""
import json
import os
import pathlib
import subprocess
import sys
import tempfile

import pytest

_TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-settings-sheet-test-"))
os.environ["BOARD_DATA"] = str(_TMP)
os.environ.setdefault("BOARD_POLICY", "strict")
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import agents, config, policy, reviewgate, reviews, runs, runsettings, store, usage
assert config.DATA == _TMP, "tests must never touch the real data folder"


def test_settings_persist_validate_and_preserve(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"unrelated": {"keep": True}, "merge_queue": "trunk"}))
    monkeypatch.setattr(config, "SETTINGS_FILE", path)
    assert runsettings.save("local_runs_max", 7) == ""
    assert runsettings.save("merge_queue.repos", {"osnova-gmbh/board": "auto"}) == ""
    data = json.loads(path.read_text())
    assert data["unrelated"] == {"keep": True}
    assert data["merge_queue"] == {"default": "trunk", "repos": {"osnova-gmbh/board": "auto"}}
    before = path.read_text()
    assert runsettings.save("review_routing.matrix", {"codex": "codex"})
    assert runsettings.save("local_runs_max", -1)
    assert runsettings.save("local_runs_max", float("nan"))
    assert runsettings.save("continuity.cost_caps_usd.pi.per_day", float("inf"))
    assert runsettings.save("vision_order", ["pi"])
    assert runsettings.save("merge_queue.repos", {"invalid": "direct"})
    assert path.read_text() == before
    path.write_text("{broken")
    assert runsettings.save("local_runs_max", 8)
    assert path.read_text() == "{broken"


def test_model_and_review_tiers_apply(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "settings.json")
    assert runsettings.save("models.small", "claude-sonnet-5-5") == ""
    assert runsettings.save("models.large", "claude-opus-5-5") == ""
    assert runsettings.save("antigravity_model_large", "gemini-4-neon-high") == ""
    assert agents.claude_model("T1", {"size": "small"}) == "claude-sonnet-5-5"
    assert agents.claude_model("T1", {"size": "large"}) == "claude-opus-5-5"
    assert config.agy_model({"size": "large"}) == "gemini-4-neon-high"
    small = {"size": "small", "engine": "codex", "model": "gpt-6.1-sol", "effort": "medium"}
    assert reviewgate.tier("claude", t=small) == {"model": "claude-sonnet-5-5", "effort": "medium"}
    assert reviewgate.tier("codex", t={"engine": "claude", "size": "small"})["model"] == "gpt-6.1-sol"
    assert reviewgate.tier("codex", t={"engine": "claude", "size": "large"})["model"] == "gpt-6.3-astra"
    assert reviewgate.tier("codex", t={"engine": "claude", "size": "small", "model": "opus"})["model"] == "gpt-6.3-astra"
    assert reviewgate.tier("claude", t={"engine": "codex", "size": "large", "model": "gpt-6.1-sol"})["model"] == "claude-sonnet-5-5"
    assert agents.read_only({"kind": "review", "engine": "antigravity"})


def test_live_local_count_uses_registered_processes(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(store, "state", {"threads": {"T1": {}, "T2": {"cloud": True}, "ORCH": {}}})
    monkeypatch.setattr(runs, "_reserved", set())
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as process:
        monkeypatch.setattr(store, "procs", {"T1": process, "T2": process, "ORCH": process})
        assert runsettings.describe()["local_running"] == 1
        store.procs.pop("T1")
        assert runsettings.describe()["local_running"] == 0
        process.stdin.close()


def test_ledger_summary_counts_conversation_deltas(tmp_path, monkeypatch):
    ledger = tmp_path / "usage.jsonl"
    rows = [
        {"ev": "start", "run": "1", "thread": "T1", "engine": "claude", "at": 1},
        {"ev": "end", "run": "1", "tokens": 100, "cum": True, "spend": 0.1},
        {"ev": "start", "run": "2", "thread": "T1", "engine": "claude", "at": 2},
        {"ev": "end", "run": "2", "tokens": 150, "cum": True, "spend": 0.2},
        {"ev": "start", "run": "3", "thread": "T2", "engine": "codex", "at": 3},
    ]
    ledger.write_text("\n".join(json.dumps(r) for r in rows))
    monkeypatch.setattr(usage, "LEDGER", ledger)
    result = {r["engine"]: r for r in usage.summary()["engines"]}
    assert result["claude"]["tokens"] == 150
    assert result["claude"]["estimated_spend"] == 0.3
    assert result["codex"]["measured_runs"] == 0
    assert result["codex"]["spend_runs"] == 0


def test_auto_matrix_and_subscription_first_failover(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "settings.json")
    # Only the readiness boundary is controlled; routing and fallback execute their real functions.
    available = {"codex", "claude", "antigravity", "pi"}
    monkeypatch.setattr(reviews, "review_ready", lambda e: e in available)
    choices = {reviews.reviewer_engine({"id": f"T{i}", "engine": "codex"}) for i in range(10)}
    assert choices == {"claude", "antigravity"}
    assert reviews.review_candidates("claude")[-1] == "pi"
    assert runsettings.save("review_routing.mode", "matrix") == ""
    assert runsettings.save("review_routing.matrix", {"codex": "claude"}) == ""
    work = {"id": "T1", "engine": "codex", "size": "small"}
    assert reviews.reviewer_engine(work) == "claude"
    assert reviews.reviewer_engine(work, visual=True) == "antigravity"
    available.remove("claude")
    assert reviews.reviewer_engine(work) == "antigravity"
    available.remove("antigravity")
    assert reviews.reviewer_engine(work) == "codex"
    available.remove("codex")
    assert reviews.reviewer_engine(work) == "pi"
    assert reviews.review_candidates("codex", visual=True) == []


def test_protected_paths_use_enforcement_matcher():
    rules, problems = policy.never_parse([{"glob": "**/.env*", "match": ["/repo/.env.local"], "not_match": ["/repo/src/app.py"]}])
    assert not problems
    assert policy._nt_covers(rules[0], "/repo/.env.local")
    assert not policy._nt_covers(rules[0], "/repo/src/app.py")


def test_effective_defaults_match_runtime(tmp_path, monkeypatch):
    from board import selfupdate
    path = tmp_path / "settings.json"
    monkeypatch.setattr(config, "SETTINGS_FILE", path)
    path.write_text('{"ci_watch": false}')
    def shown(key):
        return next(i["value"] for g in runsettings.describe()["groups"] for i in g["items"] if i["key"] == key)
    assert shown("agents") == agents.threads_engine() == "codex"
    monkeypatch.setenv("BOARD_SELF_UPDATE", "1")
    assert shown("self_update.mode") == "auto" and selfupdate.enabled()
    assert runsettings.save("self_update.mode", "manual") == ""
    assert shown("self_update.mode") == "manual" and not selfupdate.enabled()
    assert runsettings.save("self_update.mode", "auto") == ""
    monkeypatch.setenv("BOARD_SELF_UPDATE", "0")
    assert shown("self_update.mode") == "off" and not selfupdate.enabled()


def test_paid_caps_block_real_dispatch_and_driver_before_launch(tmp_path, monkeypatch):
    import time
    from board import continuity
    from board.engines import pi
    from board.engines.base import RunContext
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"continuity": {"cost_caps_usd": {"pi": {"per_thread": 5, "per_day": 20}}}}))
    monkeypatch.setattr(config, "SETTINGS_FILE", path)
    monkeypatch.setattr(config, "DATA", tmp_path)
    monkeypatch.setattr(usage, "LEDGER", tmp_path / "usage.jsonl")
    t = {"id": "T1", "engine": "pi", "cwd": str(tmp_path), "run": "idle"}
    msg = {"id": "m1", "thread": "T1", "text": "work", "state": "queued"}
    monkeypatch.setattr(store, "state", {"threads": {"T1": t}, "messages": [msg]})
    # Isolate only UI broadcasting; admission, disk ledger and driver execute real code.
    monkeypatch.setattr(store, "save_and_push", lambda *a, **k: None)
    usage.LEDGER.write_text(json.dumps({"ev": "start", "run": "r1", "thread": "T1", "engine": "pi", "cost": 5, "at": time.time()}) + "\n")
    runs.start_run("T1", msg)
    assert msg["state"] == "failed" and "per thread" in msg["answer"]
    assert not (tmp_path / "runs").exists()
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as process:
        monkeypatch.setattr(store, "procs", {"T1": process})
        monkeypatch.setattr(store, "log_decision", lambda _: None)
        t.update(run="running", pid=process.pid)
        queued = {"id": "m2", "thread": "T1", "text": "next", "state": "queued"}
        runs.start_run("T1", queued)
        assert queued["state"] == "queued" and t["run"] == "running"
        process.stdin.close()
    t.update(run="idle")
    import pytest
    with pytest.raises(RuntimeError, match="per thread"):
        pi.ENGINE.plan_run(RunContext("T1", t, msg, "blocked", "work"))
    assert "cost cap" in pi.ENGINE.ask("decide", str(tmp_path), summary_thread="T1")[1]["error"]
    assert continuity.over_cap("codex", "T1") == ""  # subscription estimates do not enforce paid caps
    # One-shot spend contributes to the same rolling day cap without inflating thread-run counts.
    usage.record_call("decider", {"engine": "pi", "model": "deepseek", "effort": "low", "cost_usd": 15})
    assert "per day" in continuity.over_cap("pi", "T9")
    paid = next(r for r in usage.summary()["engines"] if r["engine"] == "pi")
    assert paid["estimated_spend"] == 20 and paid["measured_calls"] == 1
    assert not reviews.review_ready("pi")
    assert len(usage.load()[0]) == 1
    assert runsettings.save("continuity.cost_caps_usd.pi.per_day", 30) == ""
    assert continuity.over_cap("pi", "T9") == ""
    usage.LEDGER.write_text(json.dumps({"ev": "start", "run": "r2", "thread": "R1", "budget_thread": "T1", "engine": "pi", "cost": 5, "at": time.time()}) + "\n")
    assert "per thread" in continuity.over_cap("pi", "T1")


def test_paid_helper_records_one_invocation_and_enforces_its_cost(tmp_path, monkeypatch):
    from board import continuity, tokenstats
    from board.engines import pi

    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"continuity": {"cost_caps_usd": {"pi": {"per_thread": 5, "per_day": 20}}}}))
    monkeypatch.setattr(config, "SETTINGS_FILE", settings)
    monkeypatch.setattr(config, "DATA", tmp_path)
    monkeypatch.setattr(usage, "LEDGER", tmp_path / "usage.jsonl")
    marker = tmp_path / "provider-starts"
    event = {"type": "message_end", "message": {"role": "assistant", "model": "deepseek",
             "content": [{"type": "text", "text": "ok"}],
             "usage": {"input": 2, "output": 1, "cost": {"total": 5}}}}
    cli = tmp_path / "provider.py"
    cli.write_text("from pathlib import Path\n"
                   f"with Path({str(marker)!r}).open('a') as f: f.write('started\\n')\n"
                   f"print({json.dumps(event)!r})\n")
    # Only the provider command is substituted; launch, parsing, ledger and caps are real.
    monkeypatch.setattr(config, "pi_command", lambda: [sys.executable, str(cli)])
    answer, info = pi.ENGINE.ask("summarize", str(tmp_path), model="deepseek", summary_thread="Tpaid")
    assert answer == "ok" and info["cost_usd"] == 5
    calls = usage.calls()
    assert len(calls) == 1
    assert len(tokenstats._ledger()[2]) == 1
    assert usage.paid_calls()[0]["callId"] == calls[0]["callId"]
    # Re-observing the same call's cost cannot double its contribution to a cap.
    usage.record_call_cost(calls[0]["callId"], 5, "pi", "Tpaid")
    measured = next(r for r in usage.summary()["engines"] if r["engine"] == "pi")
    assert measured["estimated_spend"] == 5 and measured["measured_calls"] == 1
    assert "per thread" in continuity.over_cap("pi", "Tpaid")
    answer, info = pi.ENGINE.ask("again", str(tmp_path), summary_thread="Tpaid")
    assert answer == "" and "cost cap" in info["error"]
    assert marker.read_text() == "started\n"


def test_runsettings_describe_does_not_block_on_store_lock(tmp_path, monkeypatch):
    import threading
    import time

    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(store, "state", {"threads": {"T1": {}, "T2": {"cloud": True}}})
    monkeypatch.setattr(runs, "_reserved", set())
    monkeypatch.setattr(store, "procs", {"T1": type("P", (), {"pid": 1})()})
    with store.lock:
        runs.refresh_local_running()

    entered = threading.Event()
    release = threading.Event()

    def hold_lock():
        with store.lock:
            entered.set()
            release.wait(5.0)

    holder = threading.Thread(target=hold_lock, daemon=True)
    holder.start()
    assert entered.wait(2.0)
    try:
        t0 = time.perf_counter()
        desc = runsettings.describe()
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.5
        assert desc["local_running"] == 1
    finally:
        release.set()
        holder.join(timeout=2.0)


def test_usage_summary_cache_incremental_and_reset(tmp_path, monkeypatch):
    ledger = tmp_path / "usage.jsonl"
    monkeypatch.setattr(usage, "LEDGER", ledger)
    rows = [
        {"ev": "start", "run": "r1", "thread": "T1", "engine": "claude", "at": 1},
        {"ev": "end", "run": "r1", "tokens": 100, "cum": True, "spend": 0.1},
        {"ev": "call", "callId": "c1", "kind": "decider", "engine": "pi", "cost": 0.25, "at": 2},
    ]
    # Write without trailing newline to ensure trailing-line handling works.
    ledger.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    first = {r["engine"]: r for r in usage.summary()["engines"]}
    assert first["claude"]["tokens"] == 100
    assert first["pi"]["estimated_spend"] == 0.25

    # Cache hit on unchanged file returns identical result without reading disk.
    with monkeypatch.context() as m:
        m.setattr(usage, "_build_summary", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should hit cache")))
        second = {r["engine"]: r for r in usage.summary()["engines"]}
        assert second == first

    # Incremental append updates summary with new run + paid call.
    with ledger.open("a", encoding="utf-8") as f:
        f.write("\n" + json.dumps({"ev": "start", "run": "r2", "thread": "T2", "engine": "codex", "at": 3}) + "\n")
        f.write(json.dumps({"ev": "end", "run": "r2", "tokens": 220}) + "\n")
    third = {r["engine"]: r for r in usage.summary()["engines"]}
    assert third["codex"]["runs"] == 1
    assert third["codex"]["tokens"] == 220
    assert third["claude"]["tokens"] == 100

    # Truncation/rewrite resets cache cleanly.
    ledger.write_text(json.dumps({"ev": "start", "run": "r3", "thread": "T3", "engine": "antigravity", "at": 4}) + "\n",
                      encoding="utf-8")
    fourth = {r["engine"]: r for r in usage.summary()["engines"]}
    assert fourth["claude"]["runs"] == 0
    assert fourth["codex"]["runs"] == 0
    assert fourth["antigravity"]["runs"] == 1


def test_primary_engine_syncs_continuity_order_and_exposes_default_where(tmp_path, monkeypatch):
    from board import continuity
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({
        "agents": "codex",
        "continuity": {
            "enabled": True,
            "order": {
                "work": ["claude", "codex", "antigravity", "pi"],
                "orch": ["claude", "codex"],
                "decider": ["codex", "claude", "pi"],
                "review": ["claude", "codex", "antigravity"],
                "probe": ["claude", "codex"],
            },
        },
    }), encoding="utf-8")
    monkeypatch.setattr(config, "SETTINGS_FILE", path)

    # Switching Primary engine to antigravity puts antigravity first in work failover order.
    assert runsettings.save("agents", "antigravity") == ""
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["agents"] == "antigravity"
    assert saved["continuity"]["order"]["work"] == ["antigravity", "claude", "codex", "pi"]
    assert continuity.order("work")[0] == "antigravity"

    # Switching Primary engine to claude also promotes claude in own-runs orders.
    assert runsettings.save("agents", "claude") == ""
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["continuity"]["order"]["work"][0] == "claude"
    assert saved["continuity"]["order"]["decider"][0] == "claude"

    # Direct edit of continuity.order.work is exposed in describe() and persists.
    assert runsettings.save("continuity.order.work", ["antigravity", "codex", "claude", "pi"]) == ""
    desc = runsettings.describe()
    by_key = {it["key"]: it for g in desc["groups"] for it in g["items"]}
    assert by_key["continuity.order.work"]["value"] == ["antigravity", "codex", "claude", "pi"]
    assert by_key["default_where"]["value"] == "cloud"


def test_trunk_reconcile_and_pr_sweep_polling_settings(tmp_path, monkeypatch):
    from board import pr_sweep, trunk_webhooks

    path = tmp_path / "settings.json"
    path.write_text(json.dumps({
        "unrelated": {"keep": True},
        "merge_queue": {"default": "trunk", "repos": {"osnova-gmbh/board": "trunk"}},
    }), encoding="utf-8")
    monkeypatch.setattr(config, "SETTINGS_FILE", path)
    monkeypatch.delenv("BOARD_TRUNK_RECONCILE_MINUTES", raising=False)

    desc = runsettings.describe()
    runs_group = next(g for g in desc["groups"] if g["name"] == "Runs")
    keys = [it["key"] for it in runs_group["items"]]
    mq_repos_idx = keys.index("merge_queue.repos")
    assert keys[mq_repos_idx + 1:mq_repos_idx + 4] == [
        "trunk_reconcile_minutes",
        "pr_unqueued_minutes",
        "pr_stale_hours",
    ]
    by_key = {it["key"]: it for it in runs_group["items"]}
    assert by_key["trunk_reconcile_minutes"]["value"] == 15
    assert "env_override" not in by_key["trunk_reconcile_minutes"]
    assert by_key["pr_unqueued_minutes"]["value"] == 10
    assert by_key["pr_stale_hours"]["value"] == 24
    assert trunk_webhooks.reconcile_interval_s() == 900.0
    assert pr_sweep.threshold("pr_unqueued_minutes", 10) == 10
    assert pr_sweep.threshold("pr_stale_hours", 24) == 24

    # Round-trip save and runtime read without clobbering unrelated keys.
    assert runsettings.save("trunk_reconcile_minutes", 30) == ""
    assert runsettings.save("pr_unqueued_minutes", 5) == ""
    assert runsettings.save("pr_stale_hours", 48) == ""
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["unrelated"] == {"keep": True}
    assert saved["merge_queue"] == {"default": "trunk", "repos": {"osnova-gmbh/board": "trunk"}}
    assert saved["trunk_reconcile_minutes"] == 30
    assert saved["pr_unqueued_minutes"] == 5
    assert saved["pr_stale_hours"] == 48
    assert trunk_webhooks.reconcile_interval_s() == 1800.0
    assert pr_sweep.threshold("pr_unqueued_minutes", 10) == 5
    assert pr_sweep.threshold("pr_stale_hours", 24) == 48

    # 0 disables periodic Trunk reconciliation cleanly.
    assert runsettings.save("trunk_reconcile_minutes", 0) == ""
    assert runsettings.save("pr_unqueued_minutes", 0) == ""
    assert trunk_webhooks.reconcile_interval_s() == 0.0
    assert pr_sweep.threshold("pr_unqueued_minutes", 10) == 0

    # Validation rejects out-of-range, non-integer, boolean, and non-numeric values.
    before = path.read_text(encoding="utf-8")
    for key, bad in [
        ("trunk_reconcile_minutes", -1),
        ("trunk_reconcile_minutes", 1441),
        ("trunk_reconcile_minutes", 1.5),
        ("trunk_reconcile_minutes", True),
        ("trunk_reconcile_minutes", "not-a-number"),
        ("pr_unqueued_minutes", -1),
        ("pr_unqueued_minutes", 1441),
        ("pr_stale_hours", 0),
        ("pr_stale_hours", -5),
        ("pr_stale_hours", 8761),
    ]:
        assert runsettings.save(key, bad), f"expected validation error for {key}={bad!r}"
    assert path.read_text(encoding="utf-8") == before

    # Env override metadata surfaces BOARD_TRUNK_RECONCILE_MINUTES while keeping saved value editable.
    monkeypatch.setenv("BOARD_TRUNK_RECONCILE_MINUTES", "5")
    ov_item = next(
        it for g in runsettings.describe()["groups"] for it in g["items"] if it["key"] == "trunk_reconcile_minutes"
    )
    assert ov_item["value"] == 0
    assert ov_item["env_override"] == {"var": "BOARD_TRUNK_RECONCILE_MINUTES", "value": "5", "effective": 5}
    assert trunk_webhooks.reconcile_interval_s() == 300.0

    monkeypatch.setenv("BOARD_TRUNK_RECONCILE_MINUTES", "0.001")
    fractional = next(
        it for g in runsettings.describe()["groups"] for it in g["items"] if it["key"] == "trunk_reconcile_minutes"
    )
    assert fractional["env_override"]["effective"] == 0.001
    assert trunk_webhooks.reconcile_interval_s() == 0.06

    monkeypatch.setenv("BOARD_TRUNK_RECONCILE_MINUTES", "0")
    ov_off = next(
        it for g in runsettings.describe()["groups"] for it in g["items"] if it["key"] == "trunk_reconcile_minutes"
    )
    assert ov_off["env_override"] == {"var": "BOARD_TRUNK_RECONCILE_MINUTES", "value": "0", "effective": 0}
    assert trunk_webhooks.reconcile_interval_s() == 0.0

    # Reset restores default; legacy nested reconcile_minutes fallback is reflected when top-level is absent.
    monkeypatch.delenv("BOARD_TRUNK_RECONCILE_MINUTES", raising=False)
    assert runsettings.save("trunk_reconcile_minutes", reset=True) == ""
    assert "trunk_reconcile_minutes" not in json.loads(path.read_text(encoding="utf-8"))
    assert trunk_webhooks.reconcile_interval_s() == 900.0
    path.write_text(json.dumps({"trunk_webhooks": {"reconcile_minutes": 25}}), encoding="utf-8")
    nested_item = next(
        it for g in runsettings.describe()["groups"] for it in g["items"] if it["key"] == "trunk_reconcile_minutes"
    )
    assert nested_item["value"] == 25
    assert trunk_webhooks.reconcile_interval_s() == 1500.0


@pytest.mark.parametrize(("raw", "expected"), [
    ({"trunk_webhooks": {"reconcile_minutes": "2.5"}}, 2.5),
    ({"merge_queue": {"reconcile_minutes": False}}, 0),
    ({"trunk_webhooks": {"reconcile_minutes": -3}}, 0),
    ({"trunk_webhooks": {"reconcile_minutes": "bad"}, "merge_queue": {"reconcile_minutes": 9}}, 15),
    ({"trunk_reconcile_minutes": "4", "trunk_webhooks": {"reconcile_minutes": 3}}, 4),
    ({"trunk_reconcile_minutes": "inf"}, 15),
])
def test_saved_reconcile_matches_runtime(tmp_path, monkeypatch, raw, expected):
    from board import trunk_webhooks

    path = tmp_path / "board-settings.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    monkeypatch.setattr(config, "SETTINGS_FILE", path)
    monkeypatch.delenv("BOARD_TRUNK_RECONCILE_MINUTES", raising=False)
    assert trunk_webhooks.reconcile_interval_s() == expected * 60
    monkeypatch.setenv("BOARD_TRUNK_RECONCILE_MINUTES", "8")
    item = next(it for g in runsettings.describe()["groups"] for it in g["items"]
                if it["key"] == "trunk_reconcile_minutes")
    assert item["value"] == expected
    assert item["env_override"]["effective"] == 8


@pytest.mark.parametrize("endpoint", ["/api/settings", "/api/run-settings"])
def test_run_settings_http_persists_trunk_reconcile_and_pr_sweep(tmp_path, monkeypatch, endpoint):
    import http.client
    import threading
    from http.server import ThreadingHTTPServer
    from board import pr_sweep, trunk_webhooks, web

    path = tmp_path / "board-settings.json"
    path.write_text(json.dumps({"unrelated": {"preserve": "yes"}}), encoding="utf-8")
    monkeypatch.setattr(config, "SETTINGS_FILE", path)
    monkeypatch.delenv("BOARD_TRUNK_RECONCILE_MINUTES", raising=False)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
    port = srv.server_port
    monkeypatch.setattr(web, "HOSTS", {f"127.0.0.1:{port}"})
    monkeypatch.setattr(web, "ORIGINS", {f"http://127.0.0.1:{port}"})
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        def req(method: str, url_path: str, body: dict | None = None, authed: bool = True) -> tuple[int, dict]:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            headers = {"Host": f"127.0.0.1:{port}"}
            if authed:
                headers["Cookie"] = f"{web.COOKIE}={config.SESSION}"
                headers["Origin"] = f"http://127.0.0.1:{port}"
            raw = None
            if body is not None:
                raw = json.dumps(body).encode("utf-8")
                headers["Content-Type"] = "application/json"
            try:
                conn.request(method, url_path, body=raw, headers=headers)
                resp = conn.getresponse()
                return resp.status, json.loads(resp.read().decode("utf-8"))
            finally:
                conn.close()

        tid = "T42"
        permissions = {"mode": "default", "allowed": ["Read"]}
        monkeypatch.setitem(store.state["threads"], tid, permissions)
        assert req("POST", "/api/settings", {"thread": tid, "mode": "plan"}) == (
            200, {"ok": True, "mode": "plan", "allowed": ["Read"]})
        mixed = {"thread": tid, "mode": "auto", "key": "trunk_reconcile_minutes", "value": 20}
        assert req("POST", "/api/settings", mixed)[0] == 400
        st_get, desc = req("GET", endpoint)
        assert st_get == 200
        runs_items = {it["key"]: it for g in desc["groups"] if g["name"] == "Runs" for it in g["items"]}
        assert runs_items["trunk_reconcile_minutes"]["value"] == 15
        assert runs_items["pr_unqueued_minutes"]["value"] == 10
        assert runs_items["pr_stale_hours"]["value"] == 24
        assert "env_override" not in runs_items["trunk_reconcile_minutes"]

        limits = {it["key"]: it["value"] for g in desc["groups"] if g["name"] == "Limits & Safety" for it in g["items"]}
        assert limits["continuity.quota"] and limits["continuity.quota_probes"]
        assert limits["continuity.probe_minutes"] == 45
        assert req("POST", endpoint, {"key": "continuity.probe_minutes", "value": 20})[0] == 400
        assert req("POST", endpoint, {"key": "continuity.probe_minutes", "value": 0})[0] == 200
        assert req("POST", endpoint, {"key": "continuity.yellow", "value": 72})[0] == 200
        assert req("POST", endpoint, {"key": "continuity.red", "value": 72})[0] == 400
        assert req("POST", endpoint, {"key": "continuity.red", "value": 77})[0] == 200
        assert req("POST", endpoint, {"key": "continuity.yellow", "reset": True})[0] == 400
        assert req("GET", "/api/quota")[1]["yellow"] == 72
        assert req("GET", "/api/quota")[1]["red"] == 77

        # Unauthenticated POST must still be rejected.
        st_unauth, _ = req("POST", endpoint, {"key": "trunk_reconcile_minutes", "value": 20}, authed=False)
        assert st_unauth == 403

        # Authenticated POST updates board-settings.json and runtime readers immediately.
        st_post, updated = req("POST", endpoint, {"key": "trunk_reconcile_minutes", "value": 25})
        assert st_post == 200
        updated_runs = {it["key"]: it for g in updated["groups"] if g["name"] == "Runs" for it in g["items"]}
        assert updated_runs["trunk_reconcile_minutes"]["value"] == 25
        assert trunk_webhooks.reconcile_interval_s() == 1500.0

        status, reread = req("GET", endpoint)
        assert status == 200
        assert next(it["value"] for g in reread["groups"] for it in g["items"]
                    if it["key"] == "trunk_reconcile_minutes") == 25
        assert permissions["mode"] == "plan" and permissions["allowed"] == ["Read"]

        st_zero, updated_zero = req("POST", endpoint, {"key": "trunk_reconcile_minutes", "value": 0})
        assert st_zero == 200
        assert {it["key"]: it for g in updated_zero["groups"] for it in g["items"]}["trunk_reconcile_minutes"]["value"] == 0
        assert trunk_webhooks.reconcile_interval_s() == 0.0

        st_unq, _ = req("POST", endpoint, {"key": "pr_unqueued_minutes", "value": 5})
        st_stale, _ = req("POST", endpoint, {"key": "pr_stale_hours", "value": 48})
        assert st_unq == 200 and st_stale == 200
        assert pr_sweep.threshold("pr_unqueued_minutes", 10) == 5
        assert pr_sweep.threshold("pr_stale_hours", 24) == 48

        disk = json.loads(path.read_text(encoding="utf-8"))
        assert disk["unrelated"] == {"preserve": "yes"}
        assert disk["trunk_reconcile_minutes"] == 0
        assert disk["pr_unqueued_minutes"] == 5
        assert disk["pr_stale_hours"] == 48

        # Invalid values return HTTP 400 and leave disk unchanged.
        before = path.read_text(encoding="utf-8")
        st_bad, err = req("POST", endpoint, {"key": "trunk_reconcile_minutes", "value": -5})
        assert st_bad == 400 and "from 0 to 1440" in err["error"]
        st_bad_stale, err_stale = req("POST", endpoint, {"key": "pr_stale_hours", "value": 0})
        assert st_bad_stale == 400 and "from 1 to 8760" in err_stale["error"]
        assert path.read_text(encoding="utf-8") == before

        # Env override is surfaced via GET.
        monkeypatch.setenv("BOARD_TRUNK_RECONCILE_MINUTES", "7")
        st_ov, desc_ov = req("GET", endpoint)
        assert st_ov == 200
        ov_item = next(it for g in desc_ov["groups"] for it in g["items"] if it["key"] == "trunk_reconcile_minutes")
        assert ov_item["env_override"] == {"var": "BOARD_TRUNK_RECONCILE_MINUTES", "value": "7", "effective": 7}
        assert trunk_webhooks.reconcile_interval_s() == 420.0
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3)


def test_repair_board_name_defaults_and_persistence(tmp_path, monkeypatch):
    import socket
    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "settings.json")
    spec = runsettings.by_key("board_name")
    assert spec["default"] == config.repair_name(socket.gethostname())
    assert config.board_name() == spec["default"]
    assert runsettings.save("board_name", "board-1") == ""
    assert runsettings.current(config.settings(), spec) == ("board-1", True)
    assert config.board_name() == "board-1"
    assert runsettings.save("board_name", "invalid name")
    assert runsettings.save("board_name", reset=True) == ""
    assert config.board_name() == spec["default"]


HOUSEKEEPING_JOBS = ["docker-vm-cache", "docker-leftovers", "orphan-processes", "finished-tests", "kernel-memory",
                     "old-work-copies", "old-scratch", "old-backups"]


def test_housekeeping_section_lists_every_job_and_threshold(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "board-settings.json")
    group = next(g for g in runsettings.describe()["groups"] if g["name"] == "Housekeeping")
    items = {it["key"]: it for it in group["items"]}
    assert set(items) == {f"housekeeping.jobs.{n}" for n in HOUSEKEEPING_JOBS} | {
        "housekeeping.worktreeDays", "housekeeping.scratchDays", "housekeeping.backupDays", "housekeeping.backupsKeep"}
    assert all(items[f"housekeeping.jobs.{n}"]["value"] is False for n in HOUSEKEEPING_JOBS)
    assert (items["housekeeping.worktreeDays"]["value"], items["housekeeping.scratchDays"]["value"],
            items["housekeeping.backupDays"]["value"], items["housekeeping.backupsKeep"]["value"]) == (3, 7, 14, 3)


@pytest.mark.parametrize("key,bad", [
    ("housekeeping.jobs.old-backups", 1), ("housekeeping.jobs.old-backups", "true"),
    ("housekeeping.worktreeDays", 0), ("housekeeping.worktreeDays", 366), ("housekeeping.worktreeDays", float("nan")),
    ("housekeeping.scratchDays", -1), ("housekeeping.scratchDays", "soon"),
    ("housekeeping.backupDays", 3651), ("housekeeping.backupsKeep", 0), ("housekeeping.backupsKeep", 1.5),
    ("housekeeping.backupsKeep", 1001),
])
def test_housekeeping_settings_refuse_bad_values_and_leave_the_file(tmp_path, monkeypatch, key, bad):
    path = tmp_path / "board-settings.json"
    path.write_text(json.dumps({"unrelated": 1}))
    monkeypatch.setattr(config, "SETTINGS_FILE", path)
    before = path.read_text()
    assert runsettings.save(key, bad)
    assert path.read_text() == before


def test_housekeeping_http_save_shows_in_the_housekeeping_route_at_once(tmp_path, monkeypatch):
    import http.client
    import threading
    from http.server import ThreadingHTTPServer
    from board import housekeeping, web

    path = tmp_path / "board-settings.json"
    path.write_text(json.dumps({"unrelated": {"keep": True}, "housekeeping": {"protect": ["x"]}}), encoding="utf-8")
    monkeypatch.setattr(config, "SETTINGS_FILE", path)
    monkeypatch.delenv("BOARD_HOUSEKEEPING", raising=False)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), web.H)
    port = srv.server_port
    monkeypatch.setattr(web, "HOSTS", {f"127.0.0.1:{port}"})
    monkeypatch.setattr(web, "ORIGINS", {f"http://127.0.0.1:{port}"})
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    try:
        def req(method, url_path, body=None):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            headers = {"Host": f"127.0.0.1:{port}", "Cookie": f"{web.COOKIE}={config.SESSION}",
                       "Origin": f"http://127.0.0.1:{port}"}
            raw = json.dumps(body).encode() if body is not None else None
            if raw:
                headers["Content-Type"] = "application/json"
            try:
                conn.request(method, url_path, body=raw, headers=headers)
                resp = conn.getresponse()
                return resp.status, json.loads(resp.read().decode())
            finally:
                conn.close()

        def on():
            st, view = req("GET", "/api/housekeeping")
            assert st == 200
            return {j["name"]: j["on"] for j in view["jobs"]}

        assert not any(on()[n] for n in HOUSEKEEPING_JOBS)
        for name in HOUSEKEEPING_JOBS:
            assert req("POST", "/api/settings", {"key": f"housekeeping.jobs.{name}", "value": True})[0] == 200
        assert all(on()[n] for n in HOUSEKEEPING_JOBS)
        assert req("POST", "/api/settings", {"key": "housekeeping.jobs.old-scratch", "value": False})[0] == 200
        assert on()["old-scratch"] is False and on()["old-backups"] is True
        for key, val in [("worktreeDays", 5), ("scratchDays", 10), ("backupDays", 30), ("backupsKeep", 6)]:
            assert req("POST", "/api/settings", {"key": f"housekeeping.{key}", "value": val})[0] == 200
        assert req("POST", "/api/settings", {"key": "housekeeping.backupsKeep", "value": 0})[0] == 400
        saved = json.loads(path.read_text())
        assert saved["unrelated"] == {"keep": True}
        assert saved["housekeeping"]["protect"] == ["x"]
        assert saved["housekeeping"]["jobs"]["old-scratch"] is False
        assert {k: saved["housekeeping"][k] for k in ("worktreeDays", "scratchDays", "backupDays", "backupsKeep")} == {
            "worktreeDays": 5, "scratchDays": 10, "backupDays": 30, "backupsKeep": 6}
        ctx = housekeeping.context(threads={})
        assert ctx.num("worktreeDays", 3) == 5 and int(ctx.num("backupsKeep", 3)) == 6
        assert req("POST", "/api/settings", {"key": "housekeeping.jobs.old-backups", "reset": True})[0] == 200
        assert on()["old-backups"] is False
        assert "old-backups" not in json.loads(path.read_text())["housekeeping"]["jobs"]
    finally:
        srv.shutdown()
        srv.server_close()
