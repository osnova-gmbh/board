"""save_and_push() latency on a realistic 1,000-thread / 10,000-message SQLite board.

Runs the real store and real SQLite in a fresh interpreter with an isolated BOARD_DATA. The "full snapshot" baseline
reproduces the save path before incremental persistence: deep-copy the whole state, rewrite every row through
``write_state`` and write + fsync a JSON cache. The incremental path is the live ``save_and_push()`` after a one-thread
edit and one appended message. The incremental save must stay far below the full snapshot and its rows must survive a
restart in a second interpreter.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap

THREADS = 1000
MESSAGES = 10000
EDITS = 20

SEED_AND_MEASURE = """
import copy, json, os, time
from board import store, config
from board.db import SqliteBoardStore
st = store.state
st["threads"] = {f"T{i}": {"id": f"T{i}", "title": f"thread {i}", "status": "working", "run": "idle",
                           "goal": "g" * 200, "done": "d" * 300, "created": store.now()} for i in range(THREADS)}
st["messages"] = [{"id": f"m{i}", "thread": f"T{i % THREADS}", "role": "agent", "state": "done",
                   "text": "x" * 400, "at": store.now()} for i in range(MESSAGES)]
store.save_and_push()
baseline = SqliteBoardStore(config.DATA / "full-snapshot-baseline.db")
baseline.write_state(copy.deepcopy(st))

def full_snapshot_save():
    cpu_start, wall_start = time.process_time(), time.perf_counter()
    with store.lock:
        snap = copy.deepcopy(st)
    baseline.write_state(snap)
    cache = config.DATA / "full-snapshot-baseline.json"
    with open(cache, "w", encoding="utf-8") as fh:
        json.dump(snap, fh)
        fh.flush()
        os.fsync(fh.fileno())
    return (time.process_time() - cpu_start) * 1e3, (time.perf_counter() - wall_start) * 1e3

full, inc = [], []
for k in range(EDITS):
    if k in (0, EDITS // 3, 2 * EDITS // 3):
        full.append(full_snapshot_save())
    with store.lock:
        st["threads"][f"T{k}"]["done"] = f"incremental step {k}"
        st["messages"].append({"id": f"n{k}", "thread": f"T{k}", "role": "agent", "state": "done",
                               "text": f"edit {k}", "at": store.now()})
    cpu_start, wall_start = time.process_time(), time.perf_counter()
    store.save_and_push()
    inc.append(((time.process_time() - cpu_start) * 1e3, (time.perf_counter() - wall_start) * 1e3))
print("RESULT " + json.dumps({"full_ms": sorted(cpu for cpu, _ in full), "inc_ms": sorted(cpu for cpu, _ in inc),
                              "full_wall_ms": sorted(wall for _, wall in full),
                              "inc_wall_ms": sorted(wall for _, wall in inc),
                              "state_json": config.STATE_FILE.exists()}))
"""

RELOAD = """
import json
from board import store
st = store.load()
print("RESULT " + json.dumps({"threads": len(st["threads"]), "messages": len(st["messages"]),
                              "done": [st["threads"][f"T{k}"]["done"] for k in range(EDITS)],
                              "last": st["messages"][-1]["id"]}))
"""


def _run(data: Path, code: str) -> dict:
    env = dict(os.environ, BOARD_DATA=str(data), BOARD_SETTINGS=str(data / "settings.json"), BOARD_CANARY="0")
    (data / "settings.json").write_text("{}", encoding="utf-8")
    prelude = f"import sys; sys.path.insert(0, '.')\nTHREADS, MESSAGES, EDITS = {THREADS}, {MESSAGES}, {EDITS}\n"
    out = subprocess.run([sys.executable, "-I", "-c", prelude + textwrap.dedent(code)],
                         cwd=Path(__file__).resolve().parents[1], env=env, check=True,
                         capture_output=True, text=True, timeout=600).stdout
    line = [ln for ln in out.splitlines() if ln.startswith("RESULT ")][-1]
    return json.loads(line[len("RESULT "):])


def test_incremental_save_and_push_beats_full_snapshot_at_1000_threads(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    got = _run(data, SEED_AND_MEASURE)
    full_median = got["full_ms"][len(got["full_ms"]) // 2]
    inc_median = got["inc_ms"][len(got["inc_ms"]) // 2]
    inc_p95 = got["inc_ms"][int(len(got["inc_ms"]) * 0.95) - 1]
    print(f"\nsave_and_push at {THREADS} threads / {MESSAGES} messages (CPU): full snapshot median {full_median:.1f} ms, "
          f"incremental median {inc_median:.1f} ms, p95 {inc_p95:.1f} ms")
    # The live save writes only changed rows and never rewrites the JSON cache.
    assert not got["state_json"], "incremental saves must not rewrite state.json"
    # Compare CPU work on both real save paths. Shared disk and scheduling delays are outside the store's control.
    assert min(got["inc_ms"]) * 5 < min(got["full_ms"]), got
    assert inc_median < full_median, got
    assert inc_p95 < min(got["full_ms"]), got
    # Interleave the full saves with incremental ones so the disk baseline samples the same run.
    # Waiting on I/O can regress even if the Python and SQLite CPU work is unchanged.
    full_wall_median = got["full_wall_ms"][len(got["full_wall_ms"]) // 2]
    inc_wall_p95 = got["inc_wall_ms"][int(len(got["inc_wall_ms"]) * 0.95) - 1]
    assert min(got["inc_wall_ms"]) * 5 < full_wall_median, got
    assert inc_wall_p95 < full_wall_median, got

    reloaded = _run(data, RELOAD)
    assert reloaded["threads"] == THREADS
    assert reloaded["messages"] == MESSAGES + EDITS
    assert reloaded["done"] == [f"incremental step {k}" for k in range(EDITS)]
    assert reloaded["last"] == f"n{EDITS - 1}"
