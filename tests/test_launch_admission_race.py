"""A completion between admission locks remains immutable through a stale start."""
from __future__ import annotations

from pathlib import Path

import pytest

from test_queue_launch_persistence import run_isolated


@pytest.mark.parametrize("busy", [True, False], ids=["busy", "reservation"])
def test_exhaustion_between_admission_locks_preserves_history(tmp_path: Path, busy: bool) -> None:
    run_isolated(tmp_path, f"""
        from board import retries, web
        sys.path.insert(0, 'tests')
        import real_post
        post = real_post.poster(web)
        retries.reset(thread, "queue")
        racing = dict(id="racing", thread=tid, text="work", state="queued", at=old,
                      deliveryId="not-local", sweepTries=runs.SWEEP_TRIES - 1)
        store.state["messages"].append(racing)
        thread["updated"] = old
        store.flush()
        entered, release = threading.Event(), threading.Event()
        failures = []

        def barrier(frame, event, arg):
            if (event == "line" and frame.f_code is runs.start_run.__code__
                    and "paused_wait" in frame.f_locals and not store.lock._is_owned()):
                entered.set()
                assert release.wait(15), "stale start was not released"
                sys.settrace(None)
            return barrier

        def stale_start():
            sys.settrace(barrier)
            try:
                runs.start_run(tid, racing)
            except BaseException as exc:
                failures.append(exc)
            finally:
                sys.settrace(None)

        worker = threading.Thread(target=stale_start)
        holder = None
        worker.start()
        try:
            assert entered.wait(10), "start did not release its first admission lock"
            runs.sweep_queue()  # A real refused launch exhausts and commits the same queued row.
            assert racing["state"] == "failed" and racing["queueExhausted"], racing
            finished = copy.deepcopy(racing)
            saved = store.board_store().read_state()
            assert message_content(saved["messages"][1]) == message_content(finished)
            holder = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(45)"])
            store.procs[tid if {busy!r} else "T_OTHER"] = holder
            thread["cloudPaused"] = "retained-question"
            release.set()
            worker.join(timeout=10)
            assert not worker.is_alive() and not failures, failures
            assert message_content(racing) == message_content(finished), racing
            assert thread["cloudPaused"] == "retained-question", thread
            assert tid not in runs._starting
            other["done"] = "saved across admission overlap"
            store.flush()  # Strict save, without substituting isolated conflicts.
            saved = store.board_store().read_state()
            assert message_content(saved["messages"][1]) == message_content(finished)
            assert saved["threads"]["T_OTHER"]["done"] == other["done"]
            assert not store.save_fault_view()
            # A distinct explicit retry remains eligible after this stale start has returned.
            thread.pop("cloudPaused")
            store.procs.pop(tid, None)
            store.procs["T_OTHER"] = holder
            code, reply = post("/api/retry", dict(id=racing["id"]))
            assert code == 200, reply
            assert post("/api/retry", dict(id=racing["id"]))[0] == 409
            retry = next(m for m in store.state["messages"] if m["id"] == reply["id"])
            assert retry["retryOf"] == racing["id"] and retry["state"] == "queued"
            store.procs.pop("T_OTHER")
            holder.terminate()
            holder.wait(timeout=10)
            runs.sweep_queue()
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline and tid in store.procs:
                time.sleep(0.05)
            assert retry["state"] == "answered", retry
            store.flush()
            saved = store.board_store().read_state()
            assert message_content(saved["messages"][1]) == message_content(finished)
            starts = [json.loads(line) for line in (config.DATA / "usage.jsonl").read_text().splitlines()]
            assert sum(row.get("ev") == "start" and row.get("thread") == tid for row in starts) == 1, starts
            assert not store.save_fault_view()
        finally:
            release.set()
            worker.join(timeout=10)
            for process in list(store.procs.values()):
                runs.kill_tree(process)
            store.procs.clear()
            if holder is not None:
                if holder.poll() is None:
                    holder.terminate()
                holder.wait(timeout=10)
    """)
