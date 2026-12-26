"""Dispatch requests over real HTTP with OS-identified callers and a disposable SQLite store."""

import json

from http_board import ROOT, scratch_dir
from test_relay_live import RelayBoard

NEW = "/api/threads/new"
WAIT = {"thread": "T6", "is": "goal_reached"}


class FollowupDispatchSafety(RelayBoard):
    def prepare_seed(self, seed):
        super().prepare_seed(seed)
        self.work = self.enterContext(scratch_dir("board-dispatch-work-"))
        self.unmanaged = self.data / "scratch" / "unmanaged"
        self.unmanaged.mkdir(parents=True)
        self.paths_alias = self.work / "data-alias"
        self.report = {"thread": "T5", "action": "2"}
        seed["threads"]["T5"].update(research=True, status="done", cwd=str(self.work), followups={
            "actions": [{"id": "1", "thread": "T6"}, {"id": "2", "after": ["1"]},
                        {"id": "3"}, {"id": "4", "after": ["3"]}],
        })
        seed["threads"]["T6"].update(cwd=str(self.data), updated="2099-01-01T00:00:00Z",
                                     followUpOf={"thread": "T5", "action": "1"})

    def brief(self, **fields):
        return {"title": "Apply the report", "first_message": "Implement the next action. FAKE-SLOW 60",
                "engine": "claude", "size": "small", "cloud": False, "cwd": str(self.work), **fields}

    def refusals(self):
        return [row for row in self.decisions() if row["decision"] == "thread-dispatch-refused"]

    def test_work_and_followups_cannot_use_the_running_checkout_or_board_data(self):
        orch, worker = self.caller("ORCH"), self.caller("T6")
        before = self.snapshot()
        for caller, folder, extra in (
            (orch, ROOT, {"follow_up_of": self.report, "start_when": [WAIT]}),
            (worker, ROOT / "board" / "..", {"via": "typed"}),
            (worker, ROOT / "board", {}),
            (orch, self.data, {}),
            (orch, self.unmanaged, {}),
        ):
            with self.subTest(folder=folder, extra=extra):
                result = self.post_as(caller, NEW, self.brief(cwd=str(folder), **extra), cookie=True, expected=400)
                self.assertIn("running Board checkout or its data folder", result["error"])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual([row["source"] for row in self.refusals()],
                         ["orchestrator", "agent T6", "agent T6", "orchestrator", "orchestrator"])

    def test_symlink_to_board_data_is_refused(self):
        try:
            self.paths_alias.symlink_to(self.data, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"directory symlinks are unavailable: {exc}")
        caller = self.caller("ORCH")
        before = self.snapshot()
        self.post_as(caller, NEW, self.brief(cwd=str(self.paths_alias)), expected=400)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(self.refusals()), 1)

    def test_orchestrator_can_dispatch_to_scratch_and_recorded_workspaces(self):
        caller = self.caller("ORCH")
        body = self.brief(start_when=[WAIT])
        del body["cwd"]
        first = self.post_as(caller, NEW, body)["thread"]
        row = self.snapshot()["threads"][first]
        folder = self.data / "scratch" / first
        self.assertTrue(folder.is_dir())
        self.assertEqual(row["scratch"], {"path": str(folder), "kind": "scratch"})
        second = self.post_as(caller, NEW, self.brief(cwd=str(folder), start_when=[WAIT]))["thread"]
        self.assertEqual(self.snapshot()["threads"][second]["cwd"], str(folder.resolve()))
        self.assertFalse(self.refusals())

    def test_missing_folder_cannot_silently_select_protected_recent_folder(self):
        body = self.brief(start_when=[WAIT])
        del body["cwd"]
        before = self.snapshot()
        _, response = self.request(NEW, body, expected=400)
        self.assertIn("running Board checkout or its data folder", json.loads(response)["error"])
        code, result = self.call("post", NEW, json.dumps(body))
        self.assertEqual(code, 1, result)
        self.assertIn("running Board checkout or its data folder", result)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(self.refusals()), 2)

    def test_report_pipeline_requires_direct_approval_even_for_one_dependency(self):
        orch = self.caller("ORCH")
        before = self.snapshot()
        for link, conds in ((self.report, WAIT), ({"thread": "T5"}, [WAIT, {"thread": "T5"}])):
            body = self.brief(follow_up_of=link, start_when=conds, via="typed")
            result = self.post_as(orch, NEW, body, expected=409)
            self.assertIn("verified supervisor", result["error"])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual([row["source"] for row in self.refusals()], ["orchestrator", "orchestrator"])

    def test_recorded_prerequisite_blocks_immediate_dispatch_until_finished(self):
        orch = self.caller("ORCH")
        before = self.snapshot()
        body = self.brief(follow_up_of=self.report)
        for request in (body, {**body, "start_when": []}, {**body, "follow_up_of": {"thread": "T5", "action": "4"}}):
            result = self.post_as(orch, NEW, request, expected=409)
            self.assertIn("Recorded prerequisites must finish", result["error"])
        for link in ({"thread": "T5"}, {"thread": "T5", "action": "unknown"}):
            result = self.post_as(orch, NEW, {**body, "follow_up_of": link}, expected=409)
            self.assertIn("Name a recorded action", result["error"])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(self.refusals()), 5)

        self.request("/api/status", {"thread": "T6", "status": "done"})
        tid = self.post_as(orch, NEW, body)["thread"]
        self.addCleanup(self.request, "/api/stop", {"thread": tid})
        snapshot = self.snapshot()
        self.assertEqual(snapshot["threads"][tid]["run"], "running")
        self.assertEqual(snapshot["threads"]["T5"]["followups"]["actions"][1]["thread"], tid)
        self.assertEqual(len(self.refusals()), 5)

    def test_existing_unapproved_wait_stays_pending_when_its_condition_is_met(self):
        result = self.evaluate(
            'from board import startwhen, store; '
            't = dict(id="T7", title="Old follow-up", run="idle", followUpOf={"thread":"T5", "action":"2"}); '
            'store.state["threads"]["T7"] = t; '
            'startwhen.put(t, [{"thread":"T5", "is":"done", "met":store.now()}], "orchestrator"); '
            'msg = dict(id="old-work", thread="T7", state="pending", text="Continue the report"); '
            'store.state["messages"].append(msg); '
            'print(json.dumps({"started":startwhen.due(), "thread":t, "message":msg}))'
        )
        self.assertEqual(result["started"], [])
        self.assertEqual(result["message"]["state"], "pending")
        self.assertIn("verified supervisor", result["thread"]["startWhen"]["blocked"])

    def test_orchestrator_can_start_a_report_action_now(self):
        orch = self.caller("ORCH")
        tid = self.post_as(orch, NEW, self.brief(follow_up_of={"thread": "T5", "action": "3"}))["thread"]
        self.addCleanup(self.request, "/api/stop", {"thread": tid})
        snapshot = self.snapshot()
        self.assertEqual(snapshot["threads"][tid]["run"], "running")
        self.assertEqual(snapshot["threads"]["T5"]["followups"]["actions"][2]["thread"], tid)
        self.assertFalse(self.refusals())

    def test_user_can_explicitly_choose_a_protected_folder_and_schedule_a_followup(self):
        _, raw = self.request(NEW, self.brief(cwd=str(ROOT), follow_up_of=self.report, start_when=[WAIT]))
        tid = json.loads(raw)["thread"]
        snapshot = self.snapshot()
        self.assertEqual(snapshot["threads"][tid]["cwd"], str(ROOT))
        self.assertEqual(snapshot["threads"][tid]["startWhen"]["by"], "user")
        self.assertEqual(snapshot["threads"][tid]["followUpOf"], self.report)

    def test_verified_supervisor_can_schedule_followup_and_orchestrator_cannot_replace_wait(self):
        body = self.brief(follow_up_of=self.report, start_when=[WAIT])
        code, result = self.call("post", NEW, json.dumps({**body, "cwd": str(self.data)}))
        self.assertEqual(code, 1, result)
        self.assertIn("running Board checkout or its data folder", result)
        code, result = self.call("post", NEW, json.dumps(body))
        self.assertEqual(code, 0, result)
        snapshot = self.snapshot()
        [tid] = set(snapshot["threads"]) - {"ORCH", "T5", "T6"}
        row = snapshot["threads"][tid]
        self.assertTrue(row["startWhen"]["by"].startswith("supervisor:"))
        self.assertEqual(row["followUpOf"], self.report)
        orch = self.caller("ORCH")
        self.post_as(orch, "/api/threads/start-when",
                     {"thread": tid, "action": "change", "start_when": [{"thread": "T5"}]}, expected=409)
        self.assertEqual(self.snapshot()["threads"][tid]["startWhen"], row["startWhen"])
        self.assertEqual(self.refusals()[-1]["thread"], tid)
