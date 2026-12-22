"""Recorded decisions carry over: an answer the owner gave on a card, or a supervisor's relayed approval, stands for
that thread, that kind of step and that resource until the thread closes. The records are the permission cards in
board.db (their thread_id references the threads table); per card the board, the step decider and the decision engine
get the thread's earlier decisions filtered by thread, kind and resource. The case: T1996's card "Start database twin,
object store and API" went to the owner again although they had approved that step on the same thread. No engine and
no command is ever run: the decider is a stand-in that records its prompts.
Run:  uv run pytest -q tests/test_recorded_decisions.py
"""
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-recorded-decisions-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for each test file, on its own BOARD_DATA
from board import config, decider, decisions, grants, permissions, policy, steps, store
from board.db import SqliteBoardStore
assert config.DATA == TMP, "tests must never touch the real data folder"
decider.ENGINE_FALLBACK = None

START_CORE = """#!/bin/sh
# Start database twin, object store and API for the clean-room run
set -e
docker network create --label board.thread=T1996 t1996-net || true
docker run -d --name t1996-db --label board.thread=T1996 --network t1996-net postgres:16
docker run -d --name t1996-minio --label board.thread=T1996 --network t1996-net minio/minio server /data
docker run -d --name t1996-api --label board.thread=T1996 --network t1996-net -p 18080:8080 t1996-api
"""


def stamp(ago: float = 0) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago))


class Base(unittest.TestCase):
    def setUp(self):
        policy.FORCED = {"preset": "hands-off"}
        self.addCleanup(setattr, policy, "FORCED", None)
        store.state.clear()
        store.state.update({"threads": {}, "messages": [], "permissions": []})
        steps._count.clear()
        config.PENDING.mkdir(parents=True, exist_ok=True)
        self.addCleanup(setattr, permissions, "file_request_ok", permissions.file_request_ok)
        permissions.file_request_ok = lambda t, req: True
        for f in config.PENDING.glob("*.json"):
            f.unlink()
        self.dir = pathlib.Path(tempfile.mkdtemp(prefix="invoice-processor-", dir=TMP))
        (self.dir / "scratch" / "steps").mkdir(parents=True)
        self.script = self.dir / "scratch" / "steps" / "02_start_core.sh"
        self.script.write_text(START_CORE, encoding="utf-8")
        self.reply, self.calls = "", []
        decider.ENGINE = lambda prompt, cwd: (self.calls.append(prompt) or self.reply, {"secs": 0.1})
        for tid in ("T1996", "T2000"):
            store.state["threads"][tid] = {"id": tid, "title": "invoice processor clean-room run",
                                           "goal": "run the clean-room test stack", "cwd": str(self.dir),
                                           "driver": "board", "status": "working", "run": "running", "options": [],
                                           "needs": "", "runId": "r1"}
        self.t = store.state["threads"]["T1996"]
        self.n = 0

    def take(self, command, tid="T1996", run=None):
        self.n += 1
        rid = f"{self.n:012x}"
        t = store.state["threads"][tid]
        f = config.PENDING / f"{rid}.json"
        f.write_text(json.dumps({"id": rid, "thread": tid, "run": run or t["runId"], "tool": "Bash", "at": stamp(),
                                 "cwd": str(self.dir), "input": {"command": command}, "proof_sha256": "x" * 64}),
                     encoding="utf-8")
        return permissions.take(f), rid

    def perm(self, rid):
        return next(p for p in store.state["permissions"] if p["id"] == rid)

    def owner_answers(self, rid, allow):
        """What the page's /api/permission does with the owner's click."""
        with store.lock:
            req = self.perm(rid)
            req["state"] = "allowed" if allow else "denied"
            req["decidedAt"] = store.now()
            permissions.card_answered(req, allow)

    def owner_writes(self, text):
        """The owner writes to the thread again: the card's no of grants.refused ends there; the record stays."""
        with store.lock:
            store.state["messages"].append({"id": f"m{self.n}", "thread": "T1996", "principal": "user", "state": "done",
                                            "at": stamp(), "text": text})
            grants.user_spoke(self.t, text, stamp(), f"m{self.n}")
        self.assertEqual(grants.refused(self.t), [])

    def new_run(self, run, tid="T1996"):
        t = store.state["threads"][tid]
        t["runId"] = run
        permissions.run_ended(tid)

    def a_card_the_owner_answers(self, allow, tid="T1996"):
        """Run 1 of the case: the step goes to the orchestrator, which passes it to the owner; the owner answers."""
        what, rid = self.take(f"sh {self.script.as_posix()}", tid)
        self.assertEqual(what, "orchestrator")
        self.reply = "STEP: user\nREASON: it starts services that look like the live stack\nCLASS: production"
        steps.decide(rid)
        self.assertEqual(self.perm(rid)["state"], "waiting", "the owner's card")
        self.owner_answers(rid, allow)
        return rid


class TheT1996CaseAsksNothingTheSecondTime(Base):
    def test_an_earlier_approval_of_that_step_on_that_thread_means_no_card(self):
        self.a_card_the_owner_answers(True)
        asked = len(self.calls)
        self.new_run("r2")
        what, rid = self.take(f"sh {self.script.as_posix()}")
        self.assertEqual(what, "allow", "the owner's approval stands for the thread")
        p = self.perm(rid)
        self.assertEqual((p["state"], p["by"]), ("allowed", "recorded"))
        self.assertEqual(len(self.calls), asked, "the orchestrator is not asked again either")
        self.assertNotEqual(self.t.get("status"), "need")

    def test_the_card_as_it_was_recorded_then_carries_over(self):
        # T1996's own record: a card the engine had passed on as only-you, approved by the owner in an earlier run
        store.state["permissions"].append({
            "id": "3296a018ed8b", "thread": "T1996", "run": "r0", "tool": "Bash", "at": stamp(600),
            "decidedAt": stamp(590), "cwd": str(self.dir), "state": "allowed",
            "input": {"command": "sh scratch/steps/02_start_core.sh"},
            "policy": {"classes": ["only-you"], "why": "the orchestrator passed this to you"}})
        what, _ = self.take("sh scratch/steps/02_start_core.sh")
        self.assertEqual(what, "allow")
        self.assertEqual(self.calls, [], "no engine call, no card")

    def test_the_same_script_another_way_is_the_same_kind(self):
        self.a_card_the_owner_answers(True)
        self.new_run("r2")
        what, _ = self.take(f"bash {self.script.as_posix()} --fresh")
        self.assertEqual(what, "allow")

    def test_another_script_is_still_decided(self):
        self.a_card_the_owner_answers(True)
        other = self.dir / "scratch" / "steps" / "03_seed.sh"
        other.write_text("#!/bin/sh\necho seed\n", encoding="utf-8")
        self.new_run("r2")
        what, _ = self.take(f"sh {other.as_posix()}")
        self.assertEqual(what, "orchestrator")


class ARefusalStands(Base):
    def test_the_owners_no_stands_in_a_later_run_in_another_form(self):
        self.a_card_the_owner_answers(False)
        asked = len(self.calls)
        self.new_run("r2")
        what, rid = self.take(f"bash {self.script.as_posix()} --fresh")
        self.assertEqual(what, "deny")
        p = self.perm(rid)
        self.assertEqual(p["by"], "recorded", "the record answers it, not a word match on the old command")
        self.assertIn("refused", p["message"])
        self.assertEqual(len(self.calls), asked, "nobody is asked again")

    def test_the_owner_writing_again_ends_the_no(self):
        self.a_card_the_owner_answers(False)
        self.owner_writes("The checks are fixed now; reconsider the next step.")
        self.new_run("r2")
        what, _ = self.take(f"bash {self.script.as_posix()} --fresh")
        self.assertEqual(what, "orchestrator", "their latest word: decided again")

    def test_a_later_approval_of_the_kind_counts(self):
        first = self.a_card_the_owner_answers(False)
        self.assertEqual(self.perm(first)["state"], "denied")
        store.state["permissions"].append({
            "id": "b" * 12, "thread": "T1996", "run": "r2", "tool": "Bash", "at": stamp(-5), "decidedAt": stamp(-5),
            "cwd": str(self.dir), "state": "allowed", "input": {"command": f"sh {self.script.as_posix()}"},
            "kinds": self.perm(first)["kinds"], "policy": {"classes": ["production"]}})
        self.new_run("r3")
        what, _ = self.take(f"bash {self.script.as_posix()} --fresh")
        self.assertEqual(what, "allow", "the latest record of the kind counts")


class OnlyThatThread(Base):
    def test_another_threads_approval_does_not_carry_over(self):
        self.a_card_the_owner_answers(True, tid="T2000")
        asked = len(self.calls)
        what, _ = self.take(f"sh {self.script.as_posix()}", tid="T1996")
        self.assertEqual(what, "orchestrator", "decided as before")
        self.assertEqual(decisions.recorded_decisions(self.t), [])
        self.assertEqual(len(self.calls), asked)

    def test_a_closed_and_reopened_thread_starts_without_them(self):
        self.a_card_the_owner_answers(True)
        with store.lock:
            grants.closed(self.t)            # every close path ends the thread's go-aheads here
        time.sleep(1.1)
        self.new_run("r2")
        what, _ = self.take(f"sh {self.script.as_posix()}")
        self.assertEqual(what, "orchestrator")


class KindAndResource(Base):
    def record(self, command, classes, by=None, state="allowed", **more):
        rec = {"id": f"{len(store.state['permissions']) + 100:012x}", "thread": "T1996", "run": "r0", "tool": "Bash",
               "at": stamp(60), "decidedAt": stamp(60), "cwd": str(self.dir), "state": state,
               "input": {"command": command}, "policy": {"classes": classes}, **more}
        if by:
            rec["by"] = by
        store.state["permissions"].append(rec)
        return rec

    def route(self, command):
        req = {"id": "c" * 12, "thread": "T1996", "run": "r1", "tool": "Bash", "cwd": str(self.dir),
               "input": {"command": command}}
        return decisions.carried_over(self.t, req, policy.command_verdict(command, str(self.dir)).need
                                      or ["flagged-step"])

    def test_the_resource_is_the_repo_or_host_the_step_acts_on(self):
        req = {"tool": "Bash", "cwd": "/w", "input": {"command": "gh pr merge 5 -R acme/shop --merge && ssh ops@db1.test uptime"}}
        self.assertEqual(decisions.step_resource(req), ["host:db1.test", "repo:acme/shop"])
        self.assertEqual(decisions.step_resource({"tool": "Bash", "cwd": "/w/x", "input": {"command": "make test"}}),
                         ["folder:/w/x"])
        self.assertEqual(decisions.step_resource({"tool": "Write", "cwd": "/w", "input": {"file_path": "a/b.txt"}}),
                         ["path:/w/a/b.txt"])

    def test_an_approval_on_one_host_is_not_one_on_another(self):
        self.record("ssh ops@stage1.test 'systemctl restart api'", ["remote-server"])
        self.assertEqual(decisions.carried_over(self.t, {"tool": "Bash", "cwd": str(self.dir), "input": {
            "command": "ssh ops@stage1.test 'systemctl restart worker'"}}, ["remote-server"])["verdict"], "allow")
        self.assertIsNone(decisions.carried_over(self.t, {"tool": "Bash", "cwd": str(self.dir), "input": {
            "command": "ssh ops@stage2.test 'systemctl restart api'"}}, ["remote-server"]))

    def test_production_carries_only_on_the_owners_own_yes_to_that_kind(self):
        step = {"tool": "Bash", "cwd": str(self.dir), "input": {"command": "ssh deploy@live.test ./deploy.sh"}}
        self.record("ssh deploy@live.test ./deploy.sh", ["production"], by="supervisor:desk")
        self.assertIsNone(decisions.carried_over(self.t, dict(step), ["production"]),
                          "a supervisor's yes never covers what only the owner decides")
        self.record("ssh deploy@live.test ./deploy.sh", ["production"])
        self.assertEqual(decisions.carried_over(self.t, dict(step), ["production"])["verdict"], "allow")
        self.assertIsNone(decisions.carried_over(self.t, dict(step), ["production", "delete-data"]),
                          "a kind the owner did not approve on this thread is still theirs")

    def test_money_people_and_keys_are_never_carried(self):
        self.record("curl -X POST https://pay.test/charge", ["spend-small"])
        self.assertIsNone(decisions.carried_over(self.t, {"tool": "Bash", "cwd": str(self.dir), "input": {
            "command": "curl -X POST https://pay.test/charge"}}, ["spend-small"]))

    def test_the_policy_and_the_orchestrators_answers_are_no_standing_decision(self):
        self.record("sh x.sh", ["flagged-step"], by="orchestrator")
        self.record("sh x.sh", ["flagged-step"], by="policy", auto=True)
        self.assertEqual(decisions.recorded_decisions(self.t), [])

    def test_a_go_ahead_the_owner_revokes_ends_its_record(self):
        step = {"tool": "Bash", "cwd": str(self.dir), "input": {"command": "ssh deploy@live.test ./deploy.sh"}}
        self.record("ssh deploy@live.test ./deploy.sh", ["production"])
        self.assertEqual(decisions.carried_over(self.t, dict(step), ["production"])["verdict"], "allow")
        with store.lock:
            grants.drop_always(self.t, "production")
        self.assertIsNone(decisions.carried_over(self.t, dict(step), ["production"]))

    def test_a_supervisors_relayed_yes_to_a_held_step_carries(self):
        self.t["goAheads"] = {"approved": {"push-feature": {
            "at": stamp(30), "by": "supervisor:desk", "step": "run `git push -u origin feat/x`",
            "commands": ["git push -u origin feat/x"], "used": "r0"}}}
        got = decisions.carried_over(self.t, {"tool": "Bash", "cwd": str(self.dir),
                                              "input": {"command": "git push -u origin feat/x"}}, ["push-feature"])
        self.assertEqual(got["verdict"], "allow")


class TheEnginesAreTold(Base):
    def test_go_ahead_lines_say_a_standing_one_holds_until_the_thread_closes(self):
        self.a_card_the_owner_answers(True)
        KindAndResource.record(self, "git push -u origin feat/x", ["push-feature"])
        standing = [g for g in grants.describe(self.t) if g.get("standing")]
        self.assertTrue(any(g["class"] == "push-feature" for g in standing))
        lines = policy.go_ahead_lines(standing)
        self.assertTrue(any(line.startswith("On this thread the user has approved") and "until the thread closes" in line
                            for line in lines), lines)
        self.assertTrue(policy.go_ahead_lines([{"by": "user", "title": "x"}])[0].startswith("For this run"))

    def test_the_step_decider_sees_the_threads_records_of_that_kind(self):
        KindAndResource.record(self, "sh scratch/steps/02_start_core.sh", ["flagged-step"], state="denied",
                               decidedAt=stamp(9999))
        KindAndResource.record(self, "sh scratch/steps/02_start_core.sh", ["flagged-step"])
        req = {"id": "d" * 12, "thread": "T1996", "run": "r1", "tool": "Bash", "cwd": str(self.dir),
               "input": {"command": "sh scratch/steps/02_start_core.sh"}, "policy": {"classes": ["flagged-step"]}}
        prompt = steps.step_prompt("T1996", self.t, req, ["flagged-step"], [])
        self.assertIn("RECORDED DECISIONS on this thread", prompt)
        self.assertIn("APPROVED", prompt)
        self.assertIn("REFUSED", prompt)
        other = dict(req, input={"command": "sh scratch/steps/09_other.sh"})
        self.assertNotIn("RECORDED DECISIONS", steps.step_prompt("T1996", self.t, other, ["flagged-step"], []))


class TheMigration(unittest.TestCase):
    def test_an_existing_database_gets_the_foreign_key(self):
        path = pathlib.Path(tempfile.mkdtemp(prefix="legacy-db-", dir=TMP)) / "board.db"
        repo = SqliteBoardStore(path)
        perms = [{"id": "p1", "thread": "T1996", "state": "allowed", "tool": "Bash", "input": {"command": "sh a.sh"}},
                 {"id": "p2", "thread": "T1996", "state": "denied", "tool": "Bash", "input": {"command": "sh b.sh"}},
                 {"id": "p3", "thread": "T9", "state": "allowed", "tool": "Bash", "input": {"command": "sh c.sh"}}]
        repo.write_state({"threads": {"T1996": {"id": "T1996", "title": "clean-room run", "status": "need"}},
                          "messages": [], "permissions": perms})
        # the decision table as an older board had it: no key to the threads table, a thread code or nothing in it
        with closing(sqlite3.connect(path, isolation_level=None)) as con:
            uid = con.execute("SELECT id FROM threads WHERE display_id='T1996'").fetchone()[0]
            con.execute("ALTER TABLE permissions RENAME TO permissions_old")
            con.execute("CREATE TABLE permissions (id TEXT PRIMARY KEY, thread_id TEXT, seq INTEGER NOT NULL, "
                        "state TEXT, created_at TEXT, body_json TEXT NOT NULL)")
            con.execute("INSERT INTO permissions SELECT id, CASE WHEN seq=1 THEN 'T1996' WHEN seq=0 THEN NULL "
                        "ELSE thread_id END, seq, state, created_at, body_json FROM permissions_old")
            con.execute("DROP TABLE permissions_old")
            self.assertEqual(con.execute("PRAGMA foreign_key_list(permissions)").fetchall(), [])
        self.assertTrue(store.ensure_decision_threads(SqliteBoardStore(path)))
        with closing(sqlite3.connect(path)) as con:
            keys = con.execute("PRAGMA foreign_key_list(permissions)").fetchall()
            self.assertTrue(any(k[2] == "threads" and k[3] == "thread_id" for k in keys))
            self.assertEqual(con.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertIsNotNone(con.execute("SELECT 1 FROM sqlite_master WHERE name=?", (SqliteBoardStore.DECISION_INDEX,)).fetchone())
            self.assertEqual(sorted(con.execute("SELECT json_extract(body_json, '$.id') FROM permissions "
                                                "WHERE thread_id=?", (uid,)).fetchall()),
                             [("p1",), ("p2",)], "the thread's decisions, filtered by its key")
            self.assertEqual(con.execute("SELECT thread_id FROM permissions WHERE id=(SELECT id FROM permissions "
                                         "WHERE json_extract(body_json, '$.id')='p3')").fetchone(), (None,))
        self.assertFalse(SqliteBoardStore(path).ensure_decision_threads(), "idempotent")
        loaded = SqliteBoardStore(path).read_state()
        self.assertEqual([p["id"] for p in loaded["permissions"]], ["p1", "p2", "p3"], "every record kept, in order")
        SqliteBoardStore(path).write_state({**loaded, "permissions": [*loaded["permissions"],
                                            {"id": "p4", "thread": "T1996", "state": "allowed"}]})
        self.assertEqual(len(SqliteBoardStore(path).read_state()["permissions"]), 4, "the board writes to it as before")

    def test_a_new_database_already_has_it_and_gets_the_index(self):
        path = pathlib.Path(tempfile.mkdtemp(prefix="new-db-", dir=TMP)) / "board.db"
        SqliteBoardStore(path)
        self.assertFalse(SqliteBoardStore(path).ensure_decision_threads())
        with closing(sqlite3.connect(path)) as con:
            self.assertIsNotNone(con.execute("SELECT 1 FROM sqlite_master WHERE name=?", (SqliteBoardStore.DECISION_INDEX,)).fetchone())


if __name__ == "__main__":
    unittest.main()
