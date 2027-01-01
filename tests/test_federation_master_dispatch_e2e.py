"""Signed three-board transport with a bounded worker in place of paid cloud engines."""

import pytest
from test_federation_fleet import NODE, _fleet_view, _node_db, _switch, _wait


from scripts.verify_federation_master_dispatch_live import prove

pytest_plugins = ["test_federation_fleet"]


@pytest.mark.parametrize("fleet", [[NODE, "node-b"]], indirect=True)
def test_balanced_execution(fleet, tmp_path):
    post, _ = fleet
    _switch(post, "master")
    assert _wait(lambda: _fleet_view(post)["summary"]["boards_healthy"] == 3)
    receipt = {"id": "bounded", "jobs": []}
    executions = {}

    def request(path, body):
        if body is not None:
            code, reply = post(path, body)
            assert code == 202, reply
            return reply
        job = next(j for j in receipt["jobs"] if j["board"] == path.split("/")[4])
        db = _node_db(tmp_path / job["board"])
        state = db.read_state()
        tid = job["thread"]
        messages = [m for m in state["messages"] if m["thread"] == tid]
        thread = state["threads"][tid]
        if not job["states"] and thread["run"] == "idle":
            assert len(messages) == 1
            if tid not in executions:
                executions[tid] = messages[0]["text"]
                thread["result"] = sum(range(101))
            thread.update(status="working", run="running")
            db.write_state(state)
            db.sync_changes_from_state(state, None, job["board"])
        elif job.get("steer") and thread["status"] != "done":
            assert len(messages) == 2 and "number of terms" in messages[1]["text"]
            thread.update(status="done", run="idle")
            db.write_state(state)
            db.sync_changes_from_state(state, None, job["board"])
        return post.request(path)[1]

    prove(request, [NODE, "node-b"], receipt, 25)
    assert receipt["passed"]
    for job in receipt["jobs"]:
        messages = _node_db(tmp_path / job["board"]).read_state()["messages"]
        assert sum(m["text"] == executions[job["thread"]] for m in messages) == 1
    assert len(executions) == len(set(executions.values())) == 2
