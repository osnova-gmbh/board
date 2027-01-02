"""Exhausted launch callbacks cannot revive finished history or duplicate retries."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest


def run_isolated(tmp_path: Path, code: str) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"agents": "fixture-agent", "local_runs_max": 1,
                                    "fixture_agent": {"enabled": True, "decider_mode": "stub"}}), encoding="utf-8")
    setup = """
        import copy, json, subprocess, sys, threading, time
        from board import config, runs, store
        from board.db import message_content
        tid = "T_EXHAUSTED"
        old = "2026-01-01T00:00:00Z"
        thread = dict(id=tid, title="work", engine="fixture-agent", driver="board",
                      status="working", run="idle", cwd=str(config.DATA), updated=old)
        message = dict(id="original", thread=tid, text="work", state="queued", at=old, deliveryId="not-local")
        other = dict(id="T_OTHER", title="other", status="need", run="idle", cwd=str(config.DATA))
        store.state.update(threads={tid: thread, "T_OTHER": other}, messages=[message], permissions=[])
        store.flush()
        runs.SWEEP_AFTER = 0
        for _ in range(runs.SWEEP_TRIES):
            message["sweepNext"] = 0
            runs.sweep_queue()
        assert message["state"] == "failed" and message["queueExhausted"], message
        original = copy.deepcopy(message)
        store.flush()

        def settle_retry(post, expected):
            # The runner leaves procs before the decision and summary finish saving.
            # Close the isolated HTTP server, then drain helpers including any they spawn.
            post.stop()
            deadline = time.monotonic() + 25
            while True:
                workers = [t for t in threading.enumerate() if t is not threading.current_thread()]
                if not workers:
                    break
                for worker in workers:
                    worker.join(max(0, deadline - time.monotonic()))
                    assert not worker.is_alive(), worker.name
            assert expected["state"] == "answered", expected

        def check_history(saved, *expected):
            # The fixture can record an automatic review after answering. It is not a retry.
            work = []
            for row in saved["messages"]:
                if row.get("review"):
                    assert row["thread"] == tid and row["by_orch"] and not row.get("retryOf"), row
                else:
                    work.append(row["id"])
            assert work == [m["id"] for m in expected], work
            assert not store.save_fault_view(), store.save_fault_view()
    """
    script = "import sys; sys.path.insert(0, '.')\n" + textwrap.dedent(setup) + textwrap.dedent(code)
    result = subprocess.run(
        [sys.executable, "-I", "-c", script], cwd=Path(__file__).resolve().parents[1],
        env=dict(os.environ, BOARD_DATA=str(tmp_path), BOARD_SETTINGS=str(settings), BOARD_CANARY="0",
                 BOARD_FIXTURE_AGENT="1", BOARD_DOTENV="0"),
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("callback", ["busy", "paused", "failed", "launch"])
def test_exhausted_message_survives_stale_launch_callback(tmp_path: Path, callback: str) -> None:
    run_isolated(tmp_path, f"""
        holder = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(45)"])
        try:
            if {callback!r} == "busy":
                store.procs[tid] = holder
                runs.start_run(tid, message)
                store.procs.pop(tid)
            elif {callback!r} == "paused":
                thread.update(cloud=True, cloudProvider="codex", cloudPaused="question")
                runs.start_run(tid, message)
                thread.pop("cloud")
                thread.pop("cloudPaused")
            elif {callback!r} == "failed":
                runs.fail_start(tid, message, "late process failure")
            else:
                runs.launch(tid, message, [sys.executable, "-I", "-c", "pass"], str(config.DATA))
                assert not list(config.LOGS.glob(f"{{tid}}-*.jsonl")), "finished history spawned a process"
            assert message_content(message) == message_content(original), message
            # A stale capacity callback must not requeue it either.
            store.procs["T_OTHER"] = holder
            assert runs.waits_for_slot(tid, message)
            assert message_content(message) == message_content(original), message
            other["done"] = "unrelated work saved"
            store.flush()
            saved = store.board_store().read_state()
            assert message_content(saved["messages"][0]) == message_content(original)
            assert saved["threads"]["T_OTHER"]["done"] == "unrelated work saved"
            assert not store.save_fault_view()
        finally:
            store.procs.clear()
            holder.terminate()
            holder.wait(timeout=10)
    """)


def test_explicit_retry_starts_once_after_exhausted_callback(tmp_path: Path) -> None:
    run_isolated(tmp_path, """
        from board import web
        sys.path.insert(0, 'tests')
        import real_post
        post = real_post.poster(web)
        holder = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(45)"])
        try:
            store.procs["T_OTHER"] = holder
            code, reply = post("/api/retry", {"id": original["id"]})
            assert code == 200, reply
            retry = next(m for m in store.state["messages"] if m["id"] == reply["id"])
            assert retry["retryOf"] == original["id"]
            assert retry["state"] == "queued" and not retry.get("queueExhausted")
            assert post("/api/retry", {"id": original["id"]})[0] == 409
            # Delayed starts of the original coexist with the legitimate capacity wait.
            runs.start_run(tid, message)
            assert thread["slotWait"]["msg"] == retry["id"]
            assert message_content(message) == message_content(original)
            store.procs.pop("T_OTHER")
            holder.terminate()
            holder.wait(timeout=10)
            workers = [threading.Thread(target=runs.sweep_queue) for _ in range(3)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=10)
                assert not worker.is_alive()
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline and (retry["state"] == "queued" or tid in store.procs):
                time.sleep(0.05)
            settle_retry(post, retry)
            other["done"] = "unrelated work saved"
            store.flush()
            saved = store.board_store().read_state()
            assert message_content(saved["messages"][0]) == message_content(original)
            assert saved["threads"]["T_OTHER"]["done"] == "unrelated work saved"
            check_history(saved, original, retry)
            starts = [json.loads(line) for line in (config.DATA / "usage.jsonl").read_text().splitlines()]
            assert sum(row.get("ev") == "start" and row.get("thread") == tid for row in starts) == 1, starts
        finally:
            for process in list(store.procs.values()):
                runs.kill_tree(process)
            store.procs.clear()
            if holder.poll() is None:
                holder.terminate()
            holder.wait(timeout=10)
    """)


def test_fourth_refusal_with_old_failure_text_keeps_finished_history(tmp_path: Path) -> None:
    run_isolated(tmp_path, """
        from board import web
        sys.path.insert(0, 'tests')
        import real_post
        post = real_post.poster(web)
        # A distinct legacy queue copy still carries the third failure's text and retry count.
        fourth = dict(original, id="fourth", state="queued", retryOf=original["id"], sweepNext=0)
        fourth.pop("queueExhausted")
        store.state["messages"].append(fourth)
        thread["updated"] = old
        store.flush()
        assert store.board_store().read_state()["messages"][1]["answer"] == original["answer"]
        runs.sweep_queue()
        assert fourth["state"] == "failed" and fourth["sweepTries"] == 4, fourth
        assert "after 4 tries" in fourth["answer"] and fourth["queueExhausted"], fourth
        finished = copy.deepcopy(fourth)
        holder = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(45)"])
        try:
            store.procs[tid] = holder
            runs.start_run(tid, fourth)
            runs.fail_start(tid, fourth, "late fourth launch failure")
            code, reply = post("/api/retry", {"id": fourth["id"]})
            assert code == 200, reply
            assert post("/api/retry", {"id": fourth["id"]})[0] == 409
            retry = next(m for m in store.state["messages"] if m["id"] == reply["id"])
            assert retry["retryOf"] == fourth["id"] and retry["state"] == "queued"
            store.procs.pop(tid)
            store.procs["T_OTHER"] = holder
            assert runs.waits_for_slot(tid, fourth)
            runs.start_run(tid, retry)
            assert thread["slotWait"]["msg"] == retry["id"]
            store.procs.pop("T_OTHER")
            holder.terminate()
            holder.wait(timeout=10)
            runs.sweep_queue()
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline and tid in store.procs:
                time.sleep(0.05)
            settle_retry(post, retry)
            other["done"] = "saved after fourth refusal"
            store.flush()
            saved = store.board_store().read_state()
            assert message_content(saved["messages"][0]) == message_content(original)
            assert message_content(saved["messages"][1]) == message_content(finished)
            assert saved["threads"]["T_OTHER"]["done"] == other["done"]
            starts = [json.loads(line) for line in (config.DATA / "usage.jsonl").read_text().splitlines()]
            assert sum(row.get("ev") == "start" and row.get("thread") == tid for row in starts) == 1, starts
            check_history(saved, original, finished, retry)
        finally:
            for process in list(store.procs.values()):
                runs.kill_tree(process)
            store.procs.clear()
            if holder.poll() is None:
                holder.terminate()
            holder.wait(timeout=10)
    """)


def test_sweep_leaves_an_inflight_launch_reserved(tmp_path: Path) -> None:
    run_isolated(tmp_path, """
        # A trace barrier selects a real interleaving without replacing any launch or I/O.
        retry = dict(id="retry", retryOf=message["id"], thread=tid, text="work", state="queued", at=old)
        store.state["messages"].append(retry)
        entered, release = threading.Event(), threading.Event()
        failures = []

        def barrier(frame, event, arg):
            if event == "call" and frame.f_code is runs._start_run.__code__:
                entered.set()
                assert release.wait(15), "launch was not released"
            return None

        def start():
            sys.settrace(barrier)
            try:
                runs.start_run(tid, retry)
            except BaseException as exc:
                failures.append(exc)
            finally:
                sys.settrace(None)

        worker = threading.Thread(target=start)
        worker.start()
        try:
            assert entered.wait(10), "start did not reserve the thread"
            for _ in range(runs.SWEEP_TRIES + 1):
                assert runs.sweep_queue() == []
            assert retry["state"] == "queued" and "sweepTries" not in retry, retry
        finally:
            release.set()
            worker.join(timeout=15)
        assert not worker.is_alive() and not failures, failures
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline and tid in store.procs:
            time.sleep(0.05)
        assert retry["state"] == "answered", retry
        store.flush()
        assert not store.save_fault_view()
    """)


def test_fast_completion_keeps_retry_metadata_after_sweep_returns(tmp_path: Path) -> None:
    run_isolated(tmp_path, """
        retry = dict(id="retry", retryOf=message["id"], thread=tid, text="work", state="queued", at=old,
                     sweepTries=2, sweepNext=0)
        store.state["messages"].append(retry)
        launched, release = threading.Event(), threading.Event()
        failures = []

        def barrier(frame, event, arg):
            if event == "return" and frame.f_code is runs.start_run.__code__:
                launched.set()
                assert release.wait(20), "sweep was not released"
            return barrier

        def sweep():
            sys.settrace(barrier)
            try:
                runs.sweep_queue()
            except BaseException as exc:
                failures.append(exc)
            finally:
                sys.settrace(None)

        worker = threading.Thread(target=sweep)
        worker.start()
        try:
            assert launched.wait(10), "sweep did not launch"
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and tid in store.procs:
                time.sleep(0.05)
            assert retry["state"] == "answered", retry
            # The finished run's helper threads (summary, decision) still write; let them settle so no newer save
            # supersedes the strict one below before it commits, and so their fields are part of the history we compare.
            helpers = [t for t in threading.enumerate() if t is not threading.current_thread() and t is not worker]
            for helper in helpers:
                helper.join(timeout=20)
                assert not helper.is_alive(), helper.name
            finished = copy.deepcopy(retry)
            store.flush()
        finally:
            release.set()
            worker.join(timeout=10)
        assert not worker.is_alive() and not failures, failures
        assert message_content(retry) == message_content(finished)
        assert "queue" not in thread["retry"]["counts"]
        assert not thread["retry"].get("exhausted")
        other["done"] = "saved after fast completion"
        store.flush()
        saved = store.board_store().read_state()
        assert message_content(saved["messages"][1]) == message_content(finished)
        assert saved["threads"]["T_OTHER"]["done"] == other["done"]
        assert not store.save_fault_view()
    """)
