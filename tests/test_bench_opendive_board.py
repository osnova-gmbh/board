"""The six-clock arithmetic of scripts/bench_opendive_board.py: what each click-loop profile spends and what it leaves out."""
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "scripts"))

import bench_opendive_board as bench

MEASURED = dict(see_a11y=30.0, see_vision=70.0, shot_bytes=125000.0, act=50.0, app=40.0, check_a11y=25.0, check_vision=65.0)


class SixClocks(unittest.TestCase):
    def compose(self, **kw):
        args = dict(think_a11y=1000.0, think_vision=1500.0, uplink_mbps=50.0) | kw
        return bench.compose(MEASURED, **args)

    def test_local_fast_path_spends_only_act_and_app(self):
        local = self.compose()["local"]
        self.assertEqual((local["see"], local["send"], local["think"], local["check"]), (0.0, 0.0, 0.0, 0.0))
        self.assertEqual(local["total"], 90.0)

    def test_a11y_loop_adds_snapshots_and_the_model(self):
        self.assertEqual(self.compose()["a11y"]["total"], 30 + 1000 + 50 + 40 + 25)

    def test_vision_loop_adds_the_wire_time_of_the_screenshot(self):
        vision = self.compose()["vision"]
        self.assertAlmostEqual(vision["send"], 20.0)        # 125000 bytes at 50 Mbit/s
        self.assertAlmostEqual(vision["total"], 70 + 20 + 1500 + 50 + 40 + 65)

    def test_a_slower_uplink_only_moves_the_vision_profile(self):
        slow = self.compose(uplink_mbps=5.0)
        self.assertAlmostEqual(slow["vision"]["send"], 200.0)
        self.assertEqual(slow["a11y"]["send"], 0.0)

    def test_summary_is_median_p95_max(self):
        self.assertEqual(bench.summarize([1.0, 2.0, 3.0, 4.0, 100.0]), {"median": 3.0, "p95": 100.0, "max": 100.0})

    def test_every_clock_is_named_once(self):
        self.assertEqual(bench.CLOCKS, ("see", "send", "think", "act", "app", "check"))


if __name__ == "__main__":
    unittest.main()
