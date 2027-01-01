"""Run on the Master with BOARD_COOKIE set to its signed-in Cookie header.

python scripts/verify_federation_master_dispatch_live.py --port 7820
Requires two idle, eligible peers running scripts/federation_proof_peer.py in isolated Board data directories.
"""

import argparse
import json
import os
import re
import time
import uuid
from http.client import HTTPConnection
from pathlib import Path

API = "/api/federation"


def prove(request, peers, receipt, timeout=180):
    deadline = time.monotonic() + timeout
    jobs = receipt["jobs"]

    def wait(check):
        while time.monotonic() < deadline:
            if check():
                return
            time.sleep(0.2)
        raise TimeoutError

    def send(path, body):
        result = request(path, body)
        wait_ack = result["delivery_id"]

        def accepted():
            reply = request(path, body)
            if reply["delivery_id"] != wait_ack or reply["outcome"] not in ("pending", "acked"):
                raise ValueError
            return reply["outcome"] == "acked"

        wait(accepted)
        return result

    def control(job, action, **fields):
        path = f"{API}/peers/{job['board']}/threads/{job['thread']}/{action}"
        send(path, dict(request_id=receipt["id"] + action, **fields))
        job[action] = "acked"

    def observe(job, target):
        rows = request(f"{API}/peers/{job['board']}/threads", None)["threads"]
        matches = [row for row in rows if row["thread"] == job["thread"]]
        if not matches:
            return False
        row, = matches
        state = "stopped" if row["stopped"] else row["status"]
        if row.get("run") == "running" and not row["stopped"]:
            state = "working"
        if state in ("working", "done", "stopped") and state not in job["states"]:
            job["states"].append(state)
        if state != target:
            return False
        prefix = job["token"] + ":"
        if not row["title"].startswith(prefix):
            return False
        count, _, result = row["title"].removeprefix(prefix).partition(":")
        if count != "1":
            raise ValueError("duplicate execution")
        job["executions"] = 1
        if target == "working":
            return result == "5050"
        if target == "done":
            if result != challenge + ":5151":
                raise ValueError("steer was not applied")
            job["evidence"] = "steered"
        elif result == "cancelled":
            job["evidence"] = "cancelled"
        else:
            return False
        job["result"] = result
        return True

    try:
        for index in range(2):
            token = receipt["id"] + str(index)
            task = dict(request_id=token, peer="auto", text=f"Federation sum {token}")
            placed = request(API + "/dispatch", task)
            if (placed["board"] not in peers or not re.fullmatch(r"[a-zA-Z0-9_.:-]+", placed["delivery_id"])
                    or not re.fullmatch(r"[a-zA-Z0-9_.:-]+", placed["thread"])):
                raise ValueError
            job = {key: placed[key] for key in ("board", "thread", "delivery_id")}
            job["states"] = []
            job["token"] = token
            jobs.append(job)
            if len({j["board"] for j in jobs}) != len(jobs):
                raise ValueError
            retry = send(API + "/dispatch", task)
            if any(retry[k] != job[k] for k in ("board", "thread", "delivery_id")):
                raise ValueError
            wait(lambda job=job: observe(job, "working"))
        challenge = uuid.uuid4().hex
        control(jobs[0], "steer", text=f"Use exclusive upper bound 102 {challenge}")
        control(jobs[1], "cancel")
        wait(lambda: observe(jobs[1], "stopped"))
        wait(lambda: observe(jobs[0], "done"))
        # Check both mirrors again after settlement, including unexpected placements.
        for peer in peers:
            rows = request(f"{API}/peers/{peer}/threads", None)["threads"]
            for job in jobs:
                records = [row for row in rows if row["title"].startswith(job["token"] + ":")]
                expected = [job["thread"]] if job["board"] == peer else []
                if [row["thread"] for row in records] != expected:
                    raise ValueError("unexpected execution placement")
                if records and records[0]["title"] != f"{job['token']}:1:{job['result']}":
                    raise ValueError("inconsistent execution record")
        receipt["passed"] = True
    finally:
        for job in jobs:
            if "stopped" not in job["states"] and "done" not in job["states"] and "cancel" not in job:
                try:
                    control(job, "cancel")
                except Exception:
                    job["cleanup"] = "unconfirmed"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--peers", nargs=2, default=["board-2", "board-3"])
    parser.add_argument("--output", type=Path, default=Path("dispatch-proof"))
    args = parser.parse_args()
    cookie = os.environ["BOARD_COOKIE"]
    origin = f"http://127.0.0.1:{args.port}"

    def request(path, body):
        conn = HTTPConnection("127.0.0.1", args.port, timeout=8)
        try:
            headers = {"Origin": origin, "Cookie": cookie, "Content-Type": "application/json"}
            conn.request("GET" if body is None else "POST", path,
                         None if body is None else json.dumps(body), headers)
            response = conn.getresponse()
            if response.status != (200 if body is None else 202):
                raise ValueError
            return json.load(response)
        finally:
            conn.close()

    receipt = {"id": uuid.uuid4().hex, "passed": False, "jobs": []}
    try:
        prove(request, args.peers, receipt)
    except Exception as error:
        receipt["failure"] = type(error).__name__
    data = json.dumps(receipt, indent=2)
    args.output.with_suffix(".json").write_text(data + "\n", encoding="utf-8")
    args.output.with_suffix(".md").write_text("# Federation dispatch proof\n\n```json\n" + data + "\n```\n", encoding="utf-8")
    return int(not receipt["passed"])


if __name__ == "__main__":
    raise SystemExit(main())
