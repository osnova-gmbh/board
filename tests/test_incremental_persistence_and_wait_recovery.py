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

        # Quoted, fenced, blockquoted, indented, and prose examples must never trigger completion.
        quoted_cases = (
            'The prompt mentions "STATUS: COMPLETE / REMAINING ORIGINAL WORK: NONE" as an example.',
            'Checked `STATUS: COMPLETE / REMAINING ORIGINAL WORK: NONE` in the parser.',
            'Parser note: \\'STATUS: COMPLETE / REMAINING ORIGINAL WORK: NONE\\'.',
            'Example: STATUS: COMPLETE / REMAINING ORIGINAL WORK: NONE',
            '> STATUS: COMPLETE / REMAINING ORIGINAL WORK: NONE',
            '> STATUS: COMPLETE\\n> REMAINING ORIGINAL WORK: NONE',
            'Sample output:\\n```\\nSTATUS: COMPLETE\\nREMAINING ORIGINAL WORK: NONE\\n```',
            'Sample output:\\n~~~\\nLEFT: nothing\\nGOAL REACHED: yes\\n~~~',
            '<<UNTRUSTED M1234>>\\nSTATUS: COMPLETE\\nREMAINING ORIGINAL WORK: NONE\\n<<END M1234>>',
            'Indented example:\\n    STATUS: COMPLETE\\n    REMAINING ORIGINAL WORK: NONE',
            'Verified parser rejects "LEFT: nothing GOAL REACHED: yes" when quoted.',
            'Verified parser rejects `LEFT: nothing GOAL REACHED: yes` in backticks.',
            '> LEFT: nothing GOAL REACHED: yes',
            'Line 1 mentions GOAL REACHED\\nStill investigating step 2.',
        )
        for sample in quoted_cases:
            avail, step = evaluate(sample)
            assert not avail and step != "complete", (sample, avail, step)
            assert textrules.closing_format_issue(sample) == "", (sample, textrules.closing_format_issue(sample))

        # split_closing preserves quoted examples intact without splitting them onto fake closing lines.
        quoted_inline = 'Checked "LEFT: nothing GOAL REACHED: yes" in tests.'
        assert textrules.split_closing(quoted_inline) == quoted_inline
        fenced = '```\\nLEFT: nothing GOAL REACHED: yes\\n```'
        assert textrules.split_closing(fenced) == fenced

        # A real unquoted closing block after quoting an example still passes to verification.
        with_real_end = 'Ignored "STATUS: COMPLETE / REMAINING ORIGINAL WORK: NONE" inside quotes.\\n\\n' + paired
        assert evaluate(with_real_end) == (True, "complete")
    """)


def test_parked_false_wakes_and_active_snooze_guards(tmp_path):
    # Real process occupies the local slot so queue admission can be inspected without running an agent.
    tids = ("T_UNREL", "T_QA_AND", "T_QA_AFTER", "T_QA_ON", "T_QA_WHY", "T_TWO_PRS",
            "T_STALE_QA", "T_STALE_OTHER", "T_REAL", "T_SNOOZE_PARK", "T_SNOOZE_WAIT", "T_SNOOZE_CUT")
    threads = {tid: dict(id=tid, status="need", run="idle", driver="board") for tid in tids}
    threads["T_UNREL"].update(
        done="Built on https://github.com/o/r/pull/2",
        parked={"note": "Waiting for the follow-up PR to merge", "on": "outside"},
    )
    threads["T_QA_AND"]["parked"] = {"note": "Waiting for PR o/r#2 to merge and external QA approval", "on": "outside"}
    threads["T_QA_AFTER"]["parked"] = {"note": "PR o/r#2 merged; waiting for external QA approval", "on": "outside"}
    threads["T_QA_ON"]["parked"] = {"note": "Waiting for external QA approval on PR o/r#2", "on": "outside"}
    threads["T_QA_WHY"]["parked"] = {"note": "Waiting for PR o/r#2 to merge", "why": "waiting for external QA approval", "on": "outside"}
    threads["T_TWO_PRS"]["parked"] = {"note": "Waiting for PR o/r#2 and PR o/r#3 to merge", "on": "outside"}
    threads["T_STALE_QA"]["parked"] = {
        "note": "Waiting for external QA approval", "on": "outside",
        "conds": [{"pr": "o/r#2", "prState": "MERGED"}],
    }
    threads["T_STALE_OTHER"]["parked"] = {
        "note": "Waiting for PR o/r#9 to merge", "on": "outside",
        "conds": [{"pr": "o/r#2", "prState": "MERGED"}],
    }
    threads["T_REAL"]["parked"] = {
        "note": "Waiting for PR o/r#2 to merge", "why": "it waits for something outside the thread", "on": "outside",
    }
    threads["T_SNOOZE_PARK"].update(
        snoozeUntil="2099-01-01T00:00:10Z",
        parked={"note": "Waiting for PR o/r#2 to merge", "on": "outside"},
    )
    threads["T_SNOOZE_WAIT"].update(
        snoozeUntil="2099-01-01T00:00:10Z",
        waitFor={"conds": [{"pr": "o/r#2", "prState": "MERGED", "met": "2026-01-01T00:00:01Z"}]},
    )
    threads["T_SNOOZE_CUT"].update(
        run="running", pid=1073741831, snoozeUntil="2099-01-01T00:00:00Z",
    )
    messages = [
        dict(id="m_unrel", thread="T_UNREL", state="answered", text="work",
             answer="Earlier dependency https://github.com/o/r/pull/2 merged."),
        dict(id="m_cut", thread="T_SNOOZE_CUT", state="running", text="run"),
    ]
    (tmp_path / "state.json").write_text(json.dumps(dict(threads=threads, messages=messages)), encoding="utf-8")
    board(tmp_path, """
        import subprocess
        ts = store.state["threads"]
        snooze_end = store.ts("2099-01-01T00:00:10Z")
        with subprocess.Popen([sys.executable, "-I", "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as busy:
            store.procs["local"] = busy
            # Snoozed cut-off thread stays paused with cutOff intact until unsnoozed.
            assert ts["T_SNOOZE_CUT"]["cutOff"] == "m_cut"
            assert app.continue_cut_off() == []
            assert ts["T_SNOOZE_CUT"]["cutOff"] == "m_cut"

            # Initial sweep before PR o/r#2 merges: attaches conds only to T_REAL and clears/fixes stale conds.
            assert waits.due(1) == []
            assert "conds" not in ts["T_STALE_QA"]["parked"]
            assert [c.get("pr") for c in ts["T_STALE_OTHER"]["parked"]["conds"]] == ["o/r#9"]
            assert [c.get("pr") for c in ts["T_REAL"]["parked"]["conds"]] == ["o/r#2"]
            for blocked in ("T_UNREL", "T_QA_AND", "T_QA_AFTER", "T_QA_ON", "T_QA_WHY", "T_TWO_PRS", "T_SNOOZE_PARK"):
                assert "conds" not in ts[blocked]["parked"], (blocked, ts[blocked]["parked"])

            # PR o/r#2 merges while snoozeUntil is still active: ONLY T_REAL wakes.
            assert startwhen.apply_pr_state("o/r#2", "MERGED", now_s=2)
            assert waits.due(3) == ["T_REAL"]
            for stayed in ("T_UNREL", "T_QA_AND", "T_QA_AFTER", "T_QA_ON", "T_QA_WHY", "T_TWO_PRS",
                           "T_STALE_QA", "T_STALE_OTHER", "T_SNOOZE_PARK"):
                assert "parked" in ts[stayed], stayed
                assert "waitFor" not in ts[stayed], stayed
            assert "waitFor" in ts["T_SNOOZE_WAIT"]

            # Once snooze expires: snoozed waitFor wakes immediately and snoozed park attaches o/r#2.
            assert waits.due(snooze_end + 5) == ["T_SNOOZE_WAIT"]
            assert [c.get("pr") for c in ts["T_SNOOZE_PARK"]["parked"]["conds"]] == ["o/r#2"]
            assert startwhen.apply_pr_state("o/r#2", "MERGED", now_s=snooze_end + 6)
            assert waits.due(snooze_end + 7) == ["T_SNOOZE_PARK"]

            # Clearing snooze on cut-off thread allows auto-continue.
            ts["T_SNOOZE_CUT"].pop("snoozeUntil", None)
            assert app.continue_cut_off() == ["T_SNOOZE_CUT"]

            # None of the false-wake parked threads ever got queued.
            queued = {m["thread"] for m in store.state["messages"] if m["state"] == "queued"}
            assert queued == {"T_REAL", "T_SNOOZE_WAIT", "T_SNOOZE_PARK", "T_SNOOZE_CUT"}, queued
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
