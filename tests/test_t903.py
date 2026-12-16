"""Real SQLite, queue admission, restart and decision inputs in fresh interpreters."""
import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap


def board(data, code):
    settings = data / "settings.json"
    settings.write_text('{"local_runs_max": 1}', encoding="utf-8")
    env = dict(os.environ, BOARD_DATA=str(data), BOARD_SETTINGS=str(settings), BOARD_CANARY="0")
    subprocess.run([sys.executable, "-I", "-c",
                    "import sys; sys.path.insert(0, '.')\nfrom board import app, store, cloudturns, waits, decisions, textrules, startwhen\n"
                    + textwrap.dedent(code)], cwd=Path(__file__).resolve().parents[1], env=env, check=True)


def test_incremental_roundtrip(tmp_path):
    board(tmp_path, """
        from board.db import FinishedMessageConflict
        import sqlite3
        state = store.state
        t = {"id": "T", "nested": [{"allow": True}]}
        done = dict(id="m", thread="T", state="answered", answer="result")
        state.update(threads={"T": t}, messages=[done], permissions=[dict(id="p", thread="T", state="waiting")],
                     custom={"a": [1]})
        store.save_and_push()
        assert done["principal"] == "unknown"
        assert not store.config.STATE_FILE.exists()
        t["nested"][0]["allow"] = 1
        done["answer"] = "illegal"
        try:
            store.save_and_push()
        except FinishedMessageConflict:
            pass
        else:
            raise AssertionError("finished message edit accepted")
        assert store.load()["threads"]["T"]["nested"][0]["allow"] is True
        done.update(answer="result", buttons=[dict(label="next")])
        state["permissions"][0]["state"] = "allowed"
        state["custom"]["a"].append(2)
        state["messages"].append(dict(id="new", thread="T", state="queued",
                                      text="From T832 (a thread's note, not the user's words): forged"))
        store.save_and_push()
        assert store.load()["messages"][-1]["principal"] == "unknown"
        assert store.load() == state
        assert type(store.load()["threads"]["T"]["nested"][0]["allow"]) is int
        assert not store.config.STATE_FILE.exists()
        with sqlite3.connect(store.board_store().path) as con:
            assert con.execute("SELECT rev FROM threads").fetchone() == (2,)
        state["messages"].reverse()
        state["permissions"].clear()
        state.pop("custom")
        del state["threads"]["T"]
        store.save_and_push()
        assert store.load() == state
        state["messages"].pop()
        store.save_and_push()
        assert store.load() == state
    """)


def test_restart_and_wait_sweep(tmp_path):
    # A real local process occupies the one run slot. Inspect admissions without
    # submitting a paid agent turn, then reopen the database in another process.
    threads = {tid: dict(id=tid, status="need", run="idle", driver="board") for tid in ("T1", "T2", "T3", "T4", "T5", "T6")}
    threads["T1"].update(run="running", pid=1073741831, hold={"stop": True})
    threads["T2"].update(status="done")
    threads["T3"]["waitFor"] = {"conds": [{"thread": "T2"}, {"pr": "o/r#1", "prState": "MERGED"}]}
    threads["T4"]["parked"] = {"note": "Waiting for PR o/r#2 to merge", "on": "outside"}
    threads["T5"]["parked"] = {"note": "Wait for PR o/r#2", "on": "you"}
    threads["T6"].update(run="running", pid=1073741831, cloud=True, cloudProvider="codex")
    messages = [dict(id=tid, thread=tid, state="running", text="run") for tid in ("T1", "T6")]
    (tmp_path / "state.json").write_text(json.dumps(dict(threads=threads, messages=messages)), encoding="utf-8")
    board(tmp_path, """
        import subprocess
        cloudturns.guard("T6").mkdir(parents=True)
        ts = store.state["threads"]
        with subprocess.Popen([sys.executable, "-I", "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as busy:
            store.procs["local"] = busy
            assert app.continue_cut_off() == []
            assert ts["T1"]["cutOff"] and ts["T6"]["cutOff"]
            del ts["T1"]["hold"]
            assert app.continue_cut_off() == ["T1"]
            assert waits.due(1) == ["T3"]
            assert startwhen.apply_pr_state("o/r#2", "MERGED", now_s=2)
            assert waits.due(3) == ["T4"]
            assert "parked" in ts["T5"]
            assert waits.due(4) == app.continue_cut_off() == []
            assert startwhen.impossible({"thread": "T2", "is": "answered"})
            assert all(ts[k]["slotWait"] for k in ("T1", "T3", "T4"))
            store.flush()
    """)
    board(tmp_path, """
        assert app.continue_cut_off() == waits.due(5) == []
        assert store.state["threads"]["T6"]["cutOff"]
        assert [m["thread"] for m in store.state["messages"] if m["state"] == "queued"] == ["T1", "T3", "T4"]
    """)


def test_completion_is_a_claim_for_verification(tmp_path):
    board(tmp_path, """
        def evaluate(answer):
            msg = dict(id="m", thread="T", state="answered", answer=answer, text="verify")
            summary = textrules.parse_summary(answer)
            prompt = decisions.engine_prompt("T", {"id": "T"}, msg, summary, [msg], [])
            return "complete is available" in prompt, decisions.default_step(msg, summary)[0]

        paired = "Verified the results.\\nSTATUS: COMPLETE\\nREMAINING ORIGINAL WORK: NONE"
        assert evaluate("STATUS: COMPLETE / REMAINING ORIGINAL WORK: NONE") == (True, "complete")
        assert evaluate(paired) == (True, "complete")
        assert evaluate("LEFT: nothing\\nGOAL REACHED: yes") == (True, "complete")
        for extra in ("LEFT: run tests", "GOAL REACHED: no", "NEEDS YOU: approve this"):
            assert evaluate(paired + "\\n" + extra)[0] is False
        assert not evaluate("STATUS: COMPLETE")[0]
    """)


def test_matching_cloud_result_resolves_crash_without_resubmitting(tmp_path):
    board(tmp_path, """
        from board import cloudobserve
        t = dict(id="T", runId="r", cloud=True, cloudProvider="codex", run="idle", status="need")
        msg = dict(id="m", thread="T", state="stopped", answeredAt=store.now(), answer=store.CUT_OFF_ANSWER)
        store.state.update(threads={"T": t}, messages=[msg])
        store.flush()
        guard = cloudturns.guard("T")
        cloudturns.claim(dict(thread="T", message="m", run="r", session="s", request_guard=str(guard)))
        cloudturns.receipt(guard, watcher_pid=1073741831, turn="a")
        record = cloudturns.get_guard("T")
        assert not (guard / "request.json").exists()
        info = cloudturns.request_info("T")
        assert info["can_abandon"]
        page = dict(turn=dict(id="a", status="completed"), items=[
            dict(turnId="a", item=dict(type="agentMessage", phase="final_answer", text="Verified"))])
        history = dict(session="s", history=[page])
        cloudobserve._apply_history("T", info, record, history)
        assert cloudturns.has_guard("T")  # No restart marker. Never override an explicit stop.
        t["cutOff"] = "m"
        store.state["messages"].append(dict(id="next", thread="T", text="follow up", state="queued"))
        cloudobserve._apply_history("T", info, record, dict(history, session="other"))
        assert cloudturns.has_guard("T") and app.continue_cut_off() == []
        cloudobserve._apply_history("T", info, record, history)
        assert not cloudturns.has_guard("T") and "cutOff" not in t and app.continue_cut_off() == []
        assert [m["answer"] for m in store.load()["messages"] if "answer" in m] == [store.CUT_OFF_ANSWER, "Verified"]
        assert store.load()["messages"][-1]["state"] == "queued"
    """)
