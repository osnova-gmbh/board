"""Supervisor handover: threshold, lock, order walking, persisted state and the brief (board/supervisor_handover.py).
Run:  python -I tests\\test_supervisor_handover.py"""
import datetime as dt
import json
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from board import supervisor_handover as sh

ORDER = {"continuity": {"order": {"supervisor": ["antigravity", "claude", "codex"], "work": ["claude"]}}}
HEALTHY = {"antigravity": {"available": True, "remaining_pct": 80.0},
           "claude": {"available": True, "remaining_pct": {"weekly": 60.0, "5h": 90.0}},
           "codex": {"available": True, "remaining_pct": 70.0}}
T0 = dt.datetime(2026, 12, 30, 12, 0, tzinfo=dt.UTC)


def hours(n: float) -> dt.datetime:
    return T0 + dt.timedelta(hours=n)


class Settings(unittest.TestCase):
    def test_supervisor_order_from_nested_order(self):
        self.assertEqual(sh.supervisor_order(ORDER), ["antigravity", "claude", "codex"])

    def test_supervisor_order_from_supervisor_order_key(self):
        s = {"continuity": {"supervisor_order": ["Codex", "claude", "codex"], "order": {"work": ["pi"]}}}
        self.assertEqual(sh.supervisor_order(s), ["codex", "claude"])

    def test_falls_back_to_plain_continuity_order(self):
        self.assertEqual(sh.supervisor_order({"continuity": {"order": ["claude", "codex"]}}), ["claude", "codex"])
        self.assertEqual(sh.supervisor_order({"continuity": {"order": {"orch": ["codex", "claude"],
                                                                        "work": ["pi"]}}}), ["codex", "claude"])
        self.assertEqual(sh.supervisor_order({"continuity": {"order": {"work": ["pi"]}}}), ["pi"])
        self.assertEqual(sh.supervisor_order({}), [])
        self.assertEqual(sh.supervisor_order(None), [])

    def test_threshold_default_and_clamp(self):
        self.assertEqual(sh.handover_threshold_pct({}), 5.0)
        self.assertEqual(sh.handover_threshold_pct({"continuity": {"supervisor_handover_pct": 12}}), 12.0)
        self.assertEqual(sh.handover_threshold_pct({"supervisor_handover_pct": 99}), 50.0)
        self.assertEqual(sh.handover_threshold_pct({"supervisor_handover_pct": -3}), 0.0)
        self.assertEqual(sh.handover_threshold_pct({"supervisor_handover_pct": "junk"}), 5.0)

    def test_lock_hours_default_and_override(self):
        self.assertEqual(sh.handover_lock_hours({}), 6.0)
        self.assertEqual(sh.handover_lock_hours({"continuity": {"supervisor_handover_lock_hours": 2}}), 2.0)
        self.assertEqual(sh.handover_lock_hours({"supervisor_handover_lock_hours": -1}), 0.0)


class Threshold(unittest.TestCase):
    def test_exactly_at_threshold_triggers(self):
        d = sh.evaluate_handover("antigravity", 5.0, ORDER, HEALTHY, {}, T0)
        self.assertTrue(d.trigger)
        self.assertEqual((d.from_engine, d.to_engine, d.remaining_pct), ("antigravity", "claude", 5.0))

    def test_just_above_threshold_does_not_trigger(self):
        d = sh.evaluate_handover("antigravity", 5.1, ORDER, HEALTHY, {}, T0)
        self.assertFalse(d.trigger)
        self.assertIsNone(d.to_engine)
        self.assertIn("above", d.reason)

    def test_weekly_value_of_a_dict_reading_counts(self):
        self.assertTrue(sh.evaluate_handover("antigravity", {"weekly": 4.0, "5h": 90.0}, ORDER, HEALTHY, {}, T0).trigger)
        self.assertFalse(sh.evaluate_handover("antigravity", {"weekly": 40.0, "5h": 1.0}, ORDER, HEALTHY, {}, T0).trigger)
        self.assertTrue(sh.evaluate_handover("antigravity", {"5h": 2.0}, ORDER, HEALTHY, {}, T0).trigger)

    def test_zero_threshold_disables(self):
        s = {"continuity": {**ORDER["continuity"], "supervisor_handover_pct": 0}}
        d = sh.evaluate_handover("antigravity", 0.0, s, HEALTHY, {}, T0)
        self.assertFalse(d.trigger)
        self.assertIn("off", d.reason)

    def test_missing_reading_declines(self):
        self.assertFalse(sh.evaluate_handover("antigravity", None, ORDER, HEALTHY, {}, T0).trigger)
        self.assertFalse(sh.evaluate_handover("antigravity", {}, ORDER, HEALTHY, {}, T0).trigger)

    def test_nan_inf_and_bool_are_rejected_across_settings_readings_and_locks(self):
        for bad in (True, False, float("nan"), float("inf"), float("-inf"), "nan", "inf", "-inf"):
            self.assertEqual(sh.handover_threshold_pct({"supervisor_handover_pct": bad}), sh.DEFAULT_THRESHOLD_PCT)
            self.assertEqual(sh.handover_lock_hours({"supervisor_handover_lock_hours": bad}), sh.DEFAULT_LOCK_HOURS)

        # inf lock hours must fall back to default and never raise OverflowError in record_handover
        fired = sh.evaluate_handover("antigravity", 2.0, ORDER, HEALTHY, {}, T0)
        self.assertTrue(fired.trigger)
        state = sh.record_handover(fired, {"continuity": {"supervisor_handover_lock_hours": float("inf")}}, T0)
        self.assertEqual(state["next_allowed_at"], "2026-12-30T18:00:00Z")

        # NaN / inf / bool quota readings must never trigger handover
        for bad_reading in (
            float("nan"),
            float("inf"),
            float("-inf"),
            True,
            False,
            {"weekly": float("nan")},
            {"weekly": float("-inf")},
            {"weekly": True},
        ):
            self.assertIsNone(sh.remaining_of(bad_reading))
            dec = sh.evaluate_handover("antigravity", bad_reading, ORDER, HEALTHY, {}, T0)
            self.assertFalse(dec.trigger, f"unexpected trigger for reading={bad_reading!r}")

        # Candidate engine with NaN/inf numeric reading is treated as unhealthy and skipped
        health = {"antigravity": 1.0, "claude": float("nan"), "codex": 70.0}
        dec = sh.evaluate_handover("antigravity", 1.0, ORDER, health, {}, T0)
        self.assertTrue(dec.trigger)
        self.assertEqual(dec.to_engine, "codex")

        # Non-finite or bool lock timestamps do not crash lock_active
        for bad_ts in (float("nan"), float("inf"), float("-inf"), True, False):
            self.assertIsNone(sh.lock_active({"next_allowed_at": bad_ts}, T0))


class Lock(unittest.TestCase):
    def test_lock_prevents_second_fire_and_expires(self):
        first = sh.evaluate_handover("antigravity", 3.0, ORDER, HEALTHY, {}, T0)
        self.assertTrue(first.trigger)
        state = sh.record_handover(first, ORDER, T0)
        self.assertEqual(state["next_allowed_at"], "2026-12-30T18:00:00Z")
        # the paired heartbeat a minute later, and one just before the end of the lock: no second fire
        for at in (T0 + dt.timedelta(minutes=1), hours(5.99)):
            again = sh.evaluate_handover("antigravity", 3.0, ORDER, HEALTHY, state, at)
            self.assertFalse(again.trigger)
            self.assertEqual(again.next_allowed_at, "2026-12-30T18:00:00Z")
        # once the lock ends, it may fire again
        self.assertTrue(sh.evaluate_handover("antigravity", 3.0, ORDER, HEALTHY, state, hours(6)).trigger)

    def test_custom_lock_hours(self):
        s = {"continuity": {**ORDER["continuity"], "supervisor_handover_lock_hours": 1}}
        state = sh.record_handover(sh.evaluate_handover("antigravity", 1.0, s, HEALTHY, {}, T0), s, T0)
        self.assertFalse(sh.evaluate_handover("antigravity", 1.0, s, HEALTHY, state, hours(0.5)).trigger)
        self.assertTrue(sh.evaluate_handover("antigravity", 1.0, s, HEALTHY, state, hours(1)).trigger)

    def test_epoch_now_and_naive_datetime_agree(self):
        state = sh.record_handover(sh.evaluate_handover("antigravity", 1.0, ORDER, HEALTHY, {}, T0), ORDER, T0)
        self.assertFalse(sh.evaluate_handover("antigravity", 1.0, ORDER, HEALTHY, state,
                                              hours(1).timestamp()).trigger)
        self.assertFalse(sh.evaluate_handover("antigravity", 1.0, ORDER, HEALTHY, state,
                                              hours(1).replace(tzinfo=None)).trigger)

    def test_state_round_trips_through_the_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(sh.read_lock_state(tmp), {})
            state = sh.record_handover(sh.evaluate_handover("antigravity", 1.0, ORDER, HEALTHY, {}, T0), ORDER, T0)
            path = sh.write_lock_state(tmp, state)
            self.assertEqual(path.name, "supervisor-handover-state.json")
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["to_engine"], "claude")
            self.assertEqual(sorted(p.name for p in pathlib.Path(tmp).iterdir()), [path.name])   # no temp left
            loaded = sh.read_lock_state(tmp)
            self.assertEqual(loaded, state)
            self.assertFalse(sh.evaluate_handover("antigravity", 1.0, ORDER, HEALTHY, loaded, hours(2)).trigger)

    def test_successive_heartbeats_through_the_state_file(self):
        """Each heartbeat reads the file, decides, and writes the lock only when a handover fired."""
        def beat(tmp, active, remaining, at):
            decision = sh.evaluate_handover(active, remaining, ORDER, HEALTHY, sh.read_lock_state(tmp), at)
            if decision.trigger:
                sh.write_lock_state(tmp, sh.record_handover(decision, ORDER, at))
            return decision

        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(beat(tmp, "antigravity", 20.0, T0).trigger)
            self.assertFalse(sh.state_path(tmp).exists())
            fired = beat(tmp, "antigravity", 4.0, hours(1))
            self.assertEqual((fired.trigger, fired.to_engine), (True, "claude"))
            first = sh.state_path(tmp).read_text(encoding="utf-8")
            paired = beat(tmp, "antigravity", 4.0, hours(1) + dt.timedelta(seconds=30))
            self.assertFalse(paired.trigger)
            self.assertEqual(paired.next_allowed_at, "2026-12-30T19:00:00Z")
            self.assertFalse(beat(tmp, "claude", 3.0, hours(4)).trigger)
            self.assertEqual(sh.state_path(tmp).read_text(encoding="utf-8"), first)
            after = beat(tmp, "claude", 3.0, hours(7))
            self.assertEqual((after.trigger, after.to_engine), (True, "codex"))
            self.assertEqual(sh.read_lock_state(tmp)["next_allowed_at"], "2026-12-31T01:00:00Z")
            self.assertEqual(sorted(p.name for p in pathlib.Path(tmp).iterdir()), [sh.STATE_FILE])

    def test_corrupt_state_file_reads_as_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            sh.state_path(tmp).write_text("{not json", encoding="utf-8")
            self.assertEqual(sh.read_lock_state(tmp), {})
            sh.state_path(tmp).write_text("[1, 2]", encoding="utf-8")
            self.assertEqual(sh.read_lock_state(tmp), {})


class Chain(unittest.TestCase):
    def test_walks_the_order(self):
        self.assertEqual(sh.evaluate_handover("antigravity", 1.0, ORDER, HEALTHY, {}, T0).to_engine, "claude")
        self.assertEqual(sh.evaluate_handover("claude", 1.0, ORDER, HEALTHY, {}, T0).to_engine, "codex")
        self.assertEqual(sh.evaluate_handover("codex", 1.0, ORDER, HEALTHY, {}, T0).to_engine, "antigravity")

    def test_skips_unavailable_and_low_quota(self):
        health = dict(HEALTHY, claude={"available": False, "remaining_pct": 90.0})
        d = sh.evaluate_handover("antigravity", 2.0, ORDER, health, {}, T0)
        self.assertEqual(d.to_engine, "codex")
        self.assertIn("claude unavailable", d.reason)
        health = dict(HEALTHY, claude={"available": True, "remaining_pct": {"weekly": 4.0}})
        d = sh.evaluate_handover("antigravity", 2.0, ORDER, health, {}, T0)
        self.assertEqual(d.to_engine, "codex")
        self.assertIn("claude at 4%", d.reason)
        health = dict(HEALTHY, claude={"exhausted": True})
        self.assertEqual(sh.evaluate_handover("antigravity", 2.0, ORDER, health, {}, T0).to_engine, "codex")

    def test_engine_missing_from_health_map_is_skipped(self):
        d = sh.evaluate_handover("antigravity", 2.0, ORDER, {"codex": True}, {}, T0)
        self.assertEqual(d.to_engine, "codex")

    def test_no_healthy_target_declines(self):
        health = {"antigravity": True, "claude": False, "codex": {"available": True, "remaining_pct": 1.0}}
        d = sh.evaluate_handover("antigravity", 2.0, ORDER, health, {}, T0)
        self.assertFalse(d.trigger)
        self.assertIsNone(d.to_engine)
        self.assertIn("no healthy engine", d.reason)

    def test_no_order_declines(self):
        d = sh.evaluate_handover("antigravity", 2.0, {}, HEALTHY, {}, T0)
        self.assertFalse(d.trigger)
        self.assertIn("no supervisor order", d.reason)

    def test_active_engine_outside_the_order_starts_at_the_top(self):
        self.assertEqual(sh.evaluate_handover("pi", 2.0, ORDER, HEALTHY, {}, T0).to_engine, "antigravity")


class Brief(unittest.TestCase):
    def test_brief_content_and_determinism(self):
        d = sh.evaluate_handover("antigravity", 4.5, ORDER, HEALTHY, {}, T0)
        kwargs = dict(generation=7, open_threads=[{"id": "T12", "title": "Fix the queue", "state": "running"}, "T13"],
                      open_prs=[{"number": "#41", "title": "Add metrics"}], directives=["Target staging"],
                      next_actions=["Watch the staging run"], now=T0)
        brief = sh.render_handover_brief(d, **kwargs)
        self.assertEqual(brief, sh.render_handover_brief(d, **kwargs))
        self.assertTrue(brief.startswith("# Supervisor handover: Board 8\n"))
        for part in ("Active supervisor engine: antigravity", "Target supervisor engine: claude",
                     "Remaining quota of the active engine: 4.5%", "- T12 Fix the queue (running)", "- T13",
                     "- #41 Add metrics", "- Target staging", "- Watch the staging run",
                     "Prepared: 2026-12-30T12:00:00Z"):
            self.assertIn(part, brief)

    def test_brief_with_nothing_open(self):
        d = sh.evaluate_handover("antigravity", 50.0, ORDER, HEALTHY, {}, T0)
        brief = sh.render_handover_brief(d)
        self.assertIn("# Supervisor handover: Next supervisor", brief)
        self.assertIn("Target supervisor engine: none", brief)
        self.assertEqual(brief.count("- none"), 4)
        self.assertNotIn("Prepared:", brief)


class Registration(unittest.TestCase):
    def test_registered_in_the_core_layer(self):
        sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
        import test_layers
        self.assertEqual(test_layers.LAYER_OF.get("supervisor_handover"), "core")
        self.assertEqual(test_layers.module_imports(test_layers.BOARD / "supervisor_handover.py"), set())


if __name__ == "__main__":
    unittest.main()
