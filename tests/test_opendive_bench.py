import unittest

from scripts.opendive_bench import desktop_point


class DesktopCoordinates(unittest.TestCase):
    def test_browser_toolbar_and_window_origin(self):
        self.assertEqual(desktop_point(335, 636, [0, 87, 0, 0]), (335, 723))
        self.assertEqual(desktop_point(10, 20, [8, 90, 50, 30]), (64, 140))
