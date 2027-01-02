"""A start_when chain through a whole real Board server and the stand-in Claude CLI: the server boots from a state
the power cut left behind (the chain's first thread had written its answer, its message still said "running"). The
startup recovery takes that answer up, the next step's turn runs in the provider, and when it answers the step after
it is released and runs too: both dependent turns execute, in order, exactly once."""
import time

from test_server_restart_http import FullBoard


def stamp(delta_s=0):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + delta_s))


class StartWhenChainThroughTheServer(FullBoard):
    def prepare_seed(self, seed):
        set_at, cwd = stamp(-600), str(self.data)
        base = {"driver": "board", "cwd": cwd, "engine": "claude", "run": "idle", "updated": set_at}
        seed["threads"]["TA"] = {**base, "id": "TA", "title": "first step", "status": "working"}
        for tid, after, line in (("TB", "TA", "second"), ("TC", "TB", "third")):
            seed["threads"][tid] = {**base, "id": tid, "title": f"{line} step", "status": "waiting",
                                    "startWhen": {"conds": [{"thread": after, "is": "answered"}],
                                                  "by": "orchestrator", "set": set_at}}
            seed["messages"].append({"id": f"m{tid.lower()}", "thread": tid, "state": "pending", "at": set_at,
                                     "text": f"Append the line '{line}' to engines.txt."})
        seed["messages"].insert(0, {"id": "mta", "thread": "TA", "text": "first step", "state": "running",
                                    "at": set_at, "startedAt": set_at, "answer": "The first step is finished."})

    def test_both_dependent_turns_run_in_order_after_the_recovered_answer(self):
        lines = self.data / "engines.txt"
        read = lambda: lines.read_text(encoding="utf-8").split() if lines.exists() else []
        self.until(read, lambda got: got == ["second", "third"], timeout=90)
        state = self.until(self.snapshot, lambda s: all(m.get("state") == "answered" for m in s["messages"]
                                                          if m["id"] in ("mta", "mtb", "mtc")), timeout=60)
        msgs = {m["id"]: m for m in state["messages"]}
        later = [m["answeredAt"] for m in state["messages"] if m["thread"] == "TA" and m["id"] != "mta" and m.get("answeredAt")]
        self.assertTrue(all(msgs["mtb"]["startedAt"] < at for at in later),
                        f"the second step was released by the recovered answer, not by a later turn of TA: {later}")
        self.assertTrue(msgs["mta"].get("answeredAt"), "the recovered answer carries its time")
        self.assertIn("TA answers", msgs["mtb"].get("startedBecause") or "")
        self.assertIn("TB answers", msgs["mtc"].get("startedBecause") or "")
        self.assertLessEqual(msgs["mtb"]["answeredAt"], msgs["mtc"].get("startedAt") or msgs["mtc"]["answeredAt"],
                             "the third step starts only after the second answered")
        self.assertIn("engines.txt", msgs["mtc"]["answer"])
        self.assertFalse(state["threads"]["TB"].get("startWhen") or state["threads"]["TC"].get("startWhen"))
        time.sleep(2)
        self.assertEqual(read(), ["second", "third"], "each step ran exactly once")
