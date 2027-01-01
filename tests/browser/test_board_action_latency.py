"""The Board UI click benchmark drives a real board server: each action reaches its result and is timed in six clocks."""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import bench_live_board as live
import bench_opendive_board as bench


def test_four_actions_are_timed_against_a_real_board():
    with tempfile.TemporaryDirectory(prefix="board-bench-ui-test-") as tmp:
        data = Path(tmp) / "data"
        live.seed(data, 30, 200, 0.05)
        board = live.Board(data)
        try:
            result = bench.measure(f"http://127.0.0.1:{board.port}", board.cookie, 3)
        finally:
            board.stop()
    assert list(result["actions"]) == ["click_tab", "open_thread", "switch_bridge_view", "toggle_settings"]
    for name, profiles in result["actions"].items():
        local, a11y, vision = (profiles[p] for p in bench.PROFILES)
        assert local["app"]["median"] > 0, name          # the page really showed the result
        assert local["total"]["median"] < a11y["total"]["median"] < vision["total"]["median"], name
        assert vision["send"]["median"] > 0 and a11y["send"]["median"] == 0
