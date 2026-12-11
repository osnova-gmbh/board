"""Room under the last thread in the list: the snooze menu of a bottom row fits inside the list.

11 Dec: the list clips what reaches past its end (it hides sideways overflow, so it clips downwards too), and the
snooze menu opened on the last threads was cut off. The list now keeps free space under its last row, at least as
tall as the menu (its offset under the icon, the heading and one line per snooze time plus "wake now").
Run:  python -I tests\test_list_bottom_space.py
"""
import pathlib
import re
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_index_ui import CSS, PAGE


class ListBottomSpace(unittest.TestCase):
    def test_the_list_has_room_for_the_snooze_menu(self):
        rule = re.search(r"^\.table-container\{([^}]*)\}", CSS, re.M)
        self.assertTrue(rule, "board.css has no .table-container rule")
        pad = re.search(r"padding-bottom:(\d+)px", rule.group(1))
        self.assertTrue(pad, "the list keeps no free space under its last thread")
        times = len(re.findall(r'\["[^"]+",\d+\]', re.search(r"const SNOOZE=\[(.*?)\];", PAGE).group(1)))
        menu = 30 + 22 + (times + 1) * 26 + 10      # offset under the icon, heading, times + "wake now", padding
        self.assertGreaterEqual(int(pad.group(1)), menu - 60)   # the bottom row itself is about 60 px tall


if __name__ == "__main__":
    unittest.main()
