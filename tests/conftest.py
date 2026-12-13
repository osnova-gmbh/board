"""Every test runs under a fixed policy, never the user's own policy.json: the strict preset, which is what the
board did before policies existed. A test that needs another policy sets board.policy.FORCED itself.

The same for the user's board-settings.json and authority.md: the suite reads the shipped *.example versions, so a
local setting (continuity on, another engine order) never changes a result, and the suite passes the same here as in CI.
A test that needs a setting sets config.SETTINGS_FILE or config.setting itself."""
import os
import pathlib
import tempfile

os.environ.setdefault("BOARD_POLICY", "strict")
_NONE = pathlib.Path(tempfile.mkdtemp(prefix="board-test-settings-"))   # empty: the files there don't exist
os.environ["BOARD_SETTINGS"] = str(_NONE / "board-settings.json")
os.environ["BOARD_AUTHORITY"] = str(_NONE / "authority.md")
