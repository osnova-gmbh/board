"""A slow or stuck board never keeps a new agent session from connecting its permission bridge.

13 Dec: agent sessions that started while the board was slow reported their board MCP server as not connected (Claude
Code gives an MCP server 30 s to start), and the steps that needed a question were turned down. The bridge (perm_mcp.py)
answers Claude Code's handshake by itself, without asking the board anything; this pins that, through the very command a
run is given (agents.mcp_config), against a board that accepts connections and never answers. And: a run is given a longer
time for the bridge to start (MCP_TIMEOUT), and a run whose bridge did not connect says so at once.
Run:  python -I tests\\test_mcp_handshake.py
"""
import json
import os
import pathlib
import queue
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-mcp-handshake-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]           # a fresh board for this file, on its own BOARD_DATA
from board import agents, config, runs

assert config.DATA == TMP, "tests must never touch the real data folder"


class StuckBoard:
    """A board that takes every connection and never says a word."""
    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self.held: list[socket.socket] = []
        threading.Thread(target=self._take, daemon=True).start()

    def _take(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            self.held.append(c)

    def close(self):
        self.sock.close()
        for c in self.held:
            c.close()


def start_bridge(port: int) -> subprocess.Popen:
    """The bridge as a run starts it: the command, arguments and environment of agents.mcp_config."""
    cfg = json.loads(agents.mcp_config("T01", "run00001"))["mcpServers"]["board"]
    env = {**os.environ, **cfg["env"], "BOARD_PORT": str(port), "BOARD_CARD_WAIT": "60"}
    return subprocess.Popen([cfg["command"], *cfg["args"]], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, env=env, text=True, bufsize=1)


class Reader:
    def __init__(self, proc):
        self.q: queue.Queue[str] = queue.Queue()
        threading.Thread(target=lambda: [self.q.put(line) for line in proc.stdout], daemon=True).start()

    def get(self, within=20.0):
        return json.loads(self.q.get(timeout=within))


class HandshakeWithAStuckBoard(unittest.TestCase):
    def setUp(self):
        self.board = StuckBoard()
        self.proc = start_bridge(self.board.port)
        self.out = Reader(self.proc)

    def tearDown(self):
        self.proc.kill()
        self.proc.wait(10)
        self.board.close()

    def say(self, **msg):
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", **msg}) + "\n")
        self.proc.stdin.flush()

    def test_it_connects_and_lists_its_tool_while_the_board_says_nothing(self):
        t0 = time.monotonic()
        self.say(id=1, method="initialize", params={"protocolVersion": "2024-11-05"})
        init = self.out.get()
        self.say(method="notifications/initialized")
        self.say(id=2, method="tools/list")
        tools = self.out.get()
        took = time.monotonic() - t0
        self.assertEqual(init["result"]["serverInfo"]["name"], "board")
        self.assertEqual([t["name"] for t in tools["result"]["tools"]], ["approve"])
        self.assertLess(took, 15, "the handshake does not wait for the board (Claude Code's limit is 30 s)")

    def test_a_question_that_waits_on_the_board_holds_back_nothing_else(self):
        self.say(id=1, method="initialize", params={})
        self.out.get()
        self.say(id=7, method="tools/call", params={"name": "approve", "arguments": {"tool_name": "Bash", "input": {"command": "ls"}}})
        t0 = time.monotonic()
        self.say(id=8, method="tools/list")
        answered = self.out.get(10)
        self.assertEqual(answered["id"], 8, "the list comes back while the question is still with the board")
        self.assertLess(time.monotonic() - t0, 10)


class RunsGetTimeToConnect(unittest.TestCase):
    def test_a_run_waits_longer_than_claude_codes_30_seconds_for_its_bridge(self):
        saved = os.environ.pop("MCP_TIMEOUT", None)
        try:
            self.assertEqual(runs.agent_env()["MCP_TIMEOUT"], runs.MCP_START_MS)
            self.assertGreater(int(runs.MCP_START_MS), 30000)
            os.environ["MCP_TIMEOUT"] = "5000"
            self.assertEqual(runs.agent_env()["MCP_TIMEOUT"], "5000", "a value set for the board is kept")
        finally:
            os.environ.pop("MCP_TIMEOUT", None)
            if saved is not None:
                os.environ["MCP_TIMEOUT"] = saved

    def test_a_run_whose_bridge_did_not_connect_is_known_from_its_init_line(self):
        up = {"type": "system", "subtype": "init", "mcp_servers": [{"name": "board", "status": "connected"}]}
        self.assertEqual(runs.bridge_down(up), "")
        self.assertEqual(runs.bridge_down({"mcp_servers": [{"name": "board", "status": "failed"}]}), "failed")
        self.assertEqual(runs.bridge_down({"mcp_servers": [{"name": "board", "status": "pending"}]}), "pending")
        self.assertEqual(runs.bridge_down({"mcp_servers": [{"name": "other", "status": "failed"}]}), "", "only the board's own")
        self.assertEqual(runs.bridge_down({}), "")


if __name__ == "__main__":
    unittest.main()
