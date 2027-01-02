"""Signed three-board transport with a bounded worker in place of paid cloud engines."""

import uuid

import pytest
from test_federation_fleet import NODE, _fleet_view, _switch, _wait


from scripts.verify_federation_master_dispatch_live import prove

NODE_ENTRY = "scripts/federation_proof_peer.py"
pytest_plugins = ["test_federation_fleet"]


@pytest.mark.parametrize("fleet", [[NODE, "node-b"]], indirect=True)
def test_balanced_execution(fleet, tmp_path):
    post, _ = fleet
    _switch(post, "master")
    assert _wait(lambda: _fleet_view(post)["summary"]["boards_healthy"] == 3)
    receipt = {"id": uuid.uuid4().hex, "jobs": []}

    def request(path, body):
        if body is None:
            return post.request(path)[1]
        code, reply = post(path, body)
        assert code == 202, reply
        return reply

    prove(request, [NODE, "node-b"], receipt, 25)
    assert receipt["passed"]
    assert [job["evidence"] for job in receipt["jobs"]] == ["steered", "cancelled"]
    for index, job in enumerate(receipt["jobs"]):
        # Match the master's placement to the actual worker starts, including retries.
        token = receipt["id"] + str(index)
        started_on = [
            peer
            for peer in (NODE, "node-b")
            for path in (tmp_path / peer / "proof-records").glob(f"{token}-*")
            if not path.suffix
        ]
        assert started_on == [job["board"]]
