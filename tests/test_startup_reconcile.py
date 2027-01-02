"""Crash recovery before the first page update."""
import pytest


@pytest.mark.parametrize("phase", ["running", "intake"])
@pytest.mark.parametrize(("answer", "expected"), [("", "stopped"), ("report", "answered")])
def test_reconcile_startup_state(phase, answer, expected, tmp_path, monkeypatch):
    monkeypatch.setenv("BOARD_DATA", str(tmp_path))
    from board import app

    threads = {"idle": {"run": "idle"}, "active": {"run": "running"}, "attached": {}}
    messages = [dict(thread=tid, state=phase, live="draft", answer=answer) for tid in (*threads, "missing")]
    messages.append(dict(thread="idle", state="queued", live="draft"))
    original = [m.copy() for m in messages]
    state = {"threads": threads, "messages": messages}
    app.reconcile_startup_state(state, {"attached"})
    for i in (0, 3):
        original[i].pop("live")
        original[i]["state"] = expected
        if expected == "answered":           # a recovered answer is stamped, so "answers" start_when waits see it
            assert messages[i].get("answeredAt")
            original[i]["answeredAt"] = messages[i]["answeredAt"]
    assert messages == original
