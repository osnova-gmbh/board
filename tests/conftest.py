"""Every test runs under a fixed policy, never the user's own policy.json: the strict preset, which is what the
board did before policies existed. A test that needs another policy sets board.policy.FORCED itself."""
import os

os.environ.setdefault("BOARD_POLICY", "strict")
