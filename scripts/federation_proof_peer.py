"""Dedicated proof peer. Start instead of server.py with isolated BOARD_DATA and node settings.

Run python -I scripts/federation_proof_peer.py on each reserved proof peer.
Only fixed arithmetic is executable. Remote text never becomes a command.
"""

import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

TASK = re.compile(r"Federation sum ([0-9a-f]{32}[01])")
STEER = re.compile(r"Use exclusive upper bound 102 ([0-9a-f]{32})")


def calculate(token, directory):
    # Each invocation creates a distinct durable start record, including retried executions.
    import uuid

    record = directory / f"{token}-{uuid.uuid4().hex}"
    record.touch(exist_ok=False)
    deadline = time.monotonic() + 90
    total = sum(range(101))
    print(total, flush=True)
    while time.monotonic() < deadline:
        if record.with_suffix(".stop").exists():
            print("cancelled", flush=True)
            return
        instruction = record.with_suffix(".instruction")
        if instruction.exists():
            match = STEER.fullmatch(instruction.read_text(encoding="ascii"))
            if match:
                print(f"{match[1]}:{total + 101}", flush=True)
                return
        time.sleep(0.05)
    raise TimeoutError


def execute(tid, token, directory):
    from board import store

    with subprocess.Popen([sys.executable, "-I", __file__, token, str(directory)],
                          stdout=subprocess.PIPE, text=True) as child:
        try:
            if child.stdout is None:
                raise RuntimeError("missing runner output")
            if child.stdout.readline().strip() != "5050":
                raise ValueError
            records = list(directory.glob(token + "-*"))
            record, = records
            with store.lock:
                thread = store.state["threads"][tid]
                thread.update(status="working", run="running", title=f"{token}:{len(records)}:5050")
                store.save_and_push(tid)
            deadline = time.monotonic() + 95
            steer = None
            while child.poll() is None:
                if time.monotonic() >= deadline:
                    raise TimeoutError
                with store.lock:
                    stopped = (thread.get("hold") or {}).get("stop")
                    instruction = next((m for m in store.state["messages"] if m["thread"] == tid
                                  and m["state"] == "queued" and m.get("source") == "federation"
                                  and STEER.fullmatch(m["text"])), None)
                    if instruction:
                        steer = instruction
                        steer["state"] = "running"
                if stopped:
                    record.with_suffix(".stop").touch()
                elif instruction:
                    temp = record.with_suffix(".tmp")
                    temp.write_text(instruction["text"], encoding="ascii")
                    temp.replace(record.with_suffix(".instruction"))
                time.sleep(0.05)
            result = child.stdout.read().strip()
            count = sum("." not in p.name for p in directory.glob(token + "-*"))
            with store.lock:
                thread.update(run="idle", title=f"{token}:{count}:{result}")
                if child.returncode == 0 and result.endswith(":5151") and steer is not None:
                    thread["status"] = "done"
                    steer["state"] = "done"
                store.save_and_push(tid)
        finally:
            if child.poll() is None:
                child.kill()


def consume(directory):
    from board import store

    while True:
        work = []
        with store.lock:
            for msg in store.state["messages"]:
                if msg.get("source") != "federation" or msg.get("state") != "queued":
                    continue
                match = TASK.fullmatch(msg["text"])
                if match and not store.state["threads"][msg["thread"]].get("hold"):
                    msg["state"] = "running"
                    work.append((msg["thread"], match[1]))
        for tid, token in work:
            threading.Thread(target=execute, args=(tid, token, directory), daemon=True).start()
        time.sleep(0.1)


if __name__ == "__main__":
    if len(sys.argv) == 3:
        calculate(sys.argv[1], Path(sys.argv[2]))
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from board import app

        root = Path(os.environ["BOARD_DATA"]) / "proof-records"
        root.mkdir(exist_ok=True)
        threading.Thread(target=consume, args=(root,), daemon=True).start()
        app.main()
