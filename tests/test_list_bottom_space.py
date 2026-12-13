"""Room under the last thread in the list: the snooze menu of a bottom row fits inside the list.

11 Dec: the list clips what reaches past its end (it hides sideways overflow, so it clips downwards too), and the
snooze menu opened on the last threads was cut off. The list now keeps free space under its last row, at least as
much as the usual menu reaches below that row (its offset under the icon, the heading and one line per snooze
time, less the part of the row under the icon), and not much more. 13 Dec: kept small on purpose; the rarer menu
of an already snoozed thread has one more line ("wake now") and may then reach a little past a long list's end.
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
        # sizes measured in a browser: the menu is its heading and padding (31 px) plus 26 px per line (the snooze
        # times); it opens 30 px under the top of the snooze icon, and that icon's top sits 85 px above the bottom
        # of its row (the pin icon and the cell's padding are under it)
        reach = 30 + 31 + times * 26 - 85
        self.assertGreaterEqual(int(pad.group(1)), reach + 4)   # a few pixels to spare
        self.assertLessEqual(int(pad.group(1)), reach + 20)     # and no long empty stretch under the last thread


if __name__ == "__main__":
    unittest.main()
