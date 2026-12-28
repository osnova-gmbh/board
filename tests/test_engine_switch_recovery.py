"""A change through the HTTP handler must survive a reload and reach the normal queue sweep."""
import json
import os
import time

from fixtures.continuity.stand_in import make_claude, make_python_cli
from http_board import HTTPBoard


class EngineSwitchRecovery(HTTPBoard):
    def prepare_environment(self, env):
        env["BOARD_CLAUDE"] = make_claude(self.data / "bin")
        client = self.data / "client.py"
        client.write_text(
            "import sys\n"
            "if '--version' in sys.argv: print('codex-cli 99.0.0')\n"
            "elif '--help' in sys.argv: print('--cloud --json')\n"
            "else: raise SystemExit('unexpected submission')\n", encoding="utf-8")
        env["BOARD_CODEX_CLOUD"] = make_python_cli(self.data / "bin", client, name="codex")
        env["PATH"] = str(self.data / "bin") + os.pathsep + env["PATH"]
        settings = {"agents": "claude", "cloud_runs_max": {"claude": 1, "codex": 1},
                    "continuity": {"enabled": True, "order": {"work": ["claude", "codex"]}}}
        (self.data / "settings.json").write_text(json.dumps(settings), encoding="utf-8")

    def prepare_seed(self, seed):
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        old = "2020-01-01T00:00:00Z"
        later = "2099-01-01T00:00:00Z"
        seed["accounts"] = {"antigravity": {"until": later}}
        for tid, engine, other in [("T5", "codex", "claude"), ("T6", "claude", "codex")]:
            t = seed["threads"][tid]
            t.pop("hold")
            move = {"at": now, "until": later, "to": engine, "from": "cloud:" + other}
            # The stored local choice can already name the target while the remote session still uses the old engine.
            t.update(engine=other if tid == "T6" else engine, cloud=True, cloudProvider=engine, cloudSid="previous", runId=tid,
                     adoptedPr={"number": 7}, updated=old, needs="Cloud request unresolved: previous turn",
                     failovers=[move, {**move, "from": engine}], movedFrom=move,
                     chainExhausted={"msg": tid}, outageResumes=[now], handoverNote="on the previous engine",
                     retry={"scope": "queue", "counts": {"queue": 2, "outage": 1, "failover": 1, "pr": 2}})
            seed["messages"].append(dict(id=tid, thread=tid, state="queued", text="repair", at=old, principal="user",
                                         sweepNext=time.time() + 600, sweepTries=2, failoverFrom=other,
                                         **({"remoteWait": time.time(), "blockingTurn": "old", "alerted": True,
                                             "deliveryId": tid} if engine == "codex" else {})))

    def switch(self, tid, engine, expected=200, **extra):
        self.request("/api/threads/engine", dict(thread=tid, engine=engine, **extra), expected=expected)
        self.command(op="flush")
        return self.snapshot()

    def test_switch_unblocks_repair_with_stale_remote_wait(self):
        self.check_switch("T5", "claude", "codex")

    def test_switch_unblocks_repair_with_stale_queue_backoff(self):
        self.check_switch("T6", "codex", "claude")

    def check_switch(self, tid, target, previous):
        before = self.snapshot()
        saved = self.switch(tid, target)
        other = "T6" if tid == "T5" else "T5"
        self.assertEqual(saved["threads"][other], before["threads"][other])
        self.assertEqual([m for m in saved["messages"] if m["thread"] == other],
                         [m for m in before["messages"] if m["thread"] == other])
        t = saved["threads"][tid]
        self.assertEqual((t["engine"], t["cloudProvider"], t["adoptedPr"]), (target, target, {"number": 7}))
        self.assertEqual(saved["accounts"], before["accounts"])
        self.assertFalse(t["needs"])
        self.assertFalse({"cloudSid", "chainExhausted", "outageResumes", "movedFrom", "handoverNote"} & t.keys())
        self.assertEqual(len(t["failovers"]), 2)
        self.assertTrue(all(f.get("clearedAt") for f in t["failovers"]))
        self.assertEqual(t["retry"]["counts"], {"pr": 2})
        m = next(m for m in saved["messages"] if m["thread"] == tid)
        self.assertEqual((m["state"], m["id"]), ("queued", tid))
        self.assertFalse({"remoteWait", "blockingTurn", "alerted", "sweepNext", "sweepTries", "failoverFrom"} & m.keys())
        # Fill the target pool with a real process. The sweep must reach capacity admission exactly once.
        result = self.evaluate("""
import subprocess
from board import continuity, runs, store
tid, target = sys.argv[2:]
t = store.state["threads"][tid]
with subprocess.Popen([sys.executable, "-I", "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as p:
    store.procs["busy"] = p
    store.state["threads"]["busy"] = dict(id="busy", cloud=True, cloudProvider=target, run="running")
    runs.sweep_queue()
    ready = {"claude", "codex"}
    print(json.dumps([t.get("slotWait", {}).get("msg"), continuity.chain_spent(t, "work"),
                      continuity.next_engine(t, target, cloud_only=True, available_cloud=ready),
                      continuity.rehome_target(t, target, before="2099-01-01T00:00:00Z",
                                               cloud_only=True, available_cloud=ready)]))
""", tid, target)
        self.assertEqual(result, [tid, False, previous, [previous, ""]])

    def test_unresolved_remote_request_refuses_switch_without_partial_mutation(self):
        before = self.snapshot()
        self.assertTrue(self.evaluate("""
from board import cloudturns
print(json.dumps(bool(cloudturns.claim(dict(thread="T5", message="T5", run="T5", session="previous",
                                          request_guard=str(cloudturns.guard("T5")))))))
"""))
        after = self.switch("T5", "claude", expected=409)
        self.assertEqual(after["threads"]["T5"], before["threads"]["T5"])
        self.assertEqual(after["messages"], before["messages"])

    def test_completed_remote_request_cannot_be_replayed_on_another_engine(self):
        before = self.snapshot()
        self.assertTrue(self.evaluate("""
from board import cloudturns
path = cloudturns.claim(dict(thread="T5", message="T5", run="T5", session="previous",
                             request_guard=str(cloudturns.guard("T5"))))
cloudturns.completed(path)
print(json.dumps(cloudturns.seen(path, "T5")))
"""))
        after = self.switch("T5", "claude", expected=409)
        self.assertEqual(after["threads"]["T5"], before["threads"]["T5"])
        self.assertEqual(after["messages"], before["messages"])

    def test_same_engine_model_change_keeps_wait_and_chain(self):
        before = self.snapshot()
        after = self.switch("T6", "claude", model="opus")
        self.assertEqual(after["threads"]["T6"]["failovers"], before["threads"]["T6"]["failovers"])
        self.assertEqual(after["threads"]["T6"]["needs"], before["threads"]["T6"]["needs"])
        self.assertEqual(after["messages"], before["messages"])

    def test_idle_engine_selection_happens_before_start_reserves_the_thread(self):
        # A missing work folder ends the start locally after engine selection, before a client can launch.
        result = self.evaluate("""
from board import runs, store
t = dict(id="ORCH", title="test", status="need", run="idle", engine="codex")
m = dict(id="queued", thread="ORCH", text="start", state="queued", at=store.now())
store.state["threads"]["ORCH"] = t
store.state["messages"].append(m)
runs.start_run("ORCH", m)
print(json.dumps([t["engine"], t.get("orchListed"), "ORCH" in store.procs]))
""")
        self.assertEqual(result, ["claude", ["claude"], False])

    def test_repeated_prompt_cannot_supply_an_interrupted_turns_answer(self):
        reader = self.data / "history.py"
        history = {"session": "previous", "history": [{"turn": {"id": "earlier", "status": "completed"},
                   "items": [{"turnId": "earlier", "item": {"type": "userMessage", "clientId": "other", "text": "repair"}},
                             {"turnId": "earlier", "item": {"type": "agentMessage", "phase": "final_answer",
                                                           "text": "earlier answer"}}]}]}
        reader.write_text("import pathlib, sys\nassert sys.argv[1:] == ['--board-observe', 'previous']\n"
                          "pathlib.Path('history-read').touch()\n"
                          f"print({json.dumps(history)!r})\n", encoding="utf-8")
        exe = make_python_cli(self.data / "bin", reader, name="history")
        result = self.evaluate("""
from board import cloudobserve, cloudturns, store
t = store.state["threads"]["T5"]
t.update(cutOff="T5", cwd=str(store.config.DATA))
msg = next(m for m in store.state["messages"] if m["thread"] == "T5")
msg.update(state="stopped", answer=store.CUT_OFF_ANSWER)
path = cloudturns.claim(dict(thread="T5", message="T5", run="T5", session="previous",
                             request_guard=str(cloudturns.guard("T5"))))
cloudturns.receipt(path, client_message="original")
cloudobserve.observe("T5", sys.argv[2])
assert cloudturns.has_guard(path) and t.get("cutOff") == "T5"
cloudturns.completed(path)
changed = cloudobserve._reconcile_collected("T5", sys.argv[2])
print(json.dumps([changed, t.get("cutOff"), msg["state"], msg["answer"] == store.CUT_OFF_ANSWER]))
""", exe)
        self.assertTrue((self.data / "history-read").exists())
        self.assertEqual(result, [False, "T5", "stopped", True])
