"""Settings behavior through real persistence, ledger files and routing calls."""
import json
import subprocess
import sys

from board import agents, config, policy, reviewgate, reviews, runs, runsettings, store, usage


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
    assert runsettings.save("review_routing.mode", "auto") == ""
    choices = {reviews.reviewer_engine({"id": f"T{i}", "engine": "codex"}) for i in range(10)}
    assert choices == {"claude", "antigravity"}
    assert reviews.review_candidates("claude")[-1] == "pi"
    assert runsettings.save("review_routing.mode", "matrix") == ""
    assert runsettings.save("review_routing.matrix", {"codex": "claude"}) == ""
    work = {"id": "T1", "engine": "codex", "size": "small"}
    assert reviews.reviewer_engine(work) == "claude"
    assert reviews.reviewer_engine(work, vision=True) == "antigravity"
    available.remove("claude")
    assert reviews.reviewer_engine(work) == "antigravity"
    available.remove("antigravity")
    assert reviews.reviewer_engine(work) == "codex"
    available.remove("codex")
    assert reviews.reviewer_engine(work) == "pi"
    assert reviews.review_candidates("codex", vision=True) == []


def test_protected_paths_use_enforcement_matcher():
    rules, problems = policy.never_parse([{"glob": "**/.env*", "match": ["/repo/.env.local"], "not_match": ["/repo/src/app.py"]}])
    assert not problems
    assert policy._nt_covers(rules[0], "/repo/.env.local")
    assert not policy._nt_covers(rules[0], "/repo/src/app.py")
