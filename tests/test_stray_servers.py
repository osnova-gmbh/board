"""Loopback Board API with a simulated Windows process table."""
import json
from unittest.mock import patch

from test_real_http_lifecycle import BoardCase


class StrayServers(BoardCase):
    def test_only_confirmed_orphans_from_startup_can_be_stopped(self):
        from board import stray_servers as servers
        self.start_server()
        root = r"C:\Board checkout"
        script = root + r"\.worktrees\T5\server.py"

        def process(pid, cmd=f'python -I "{script}"', **changes):
            return {"pid": pid, "name": "python.exe", "cmd": cmd, "parent": 900, "born": pid * 100, **changes}

        rows = [process(10), process(11, f'node "{script}"', name="node.exe"), process(12, parent=15),
                process(13, f'python other.py "{script}"'), process(14, f'python -c "{script}"'),
                {"pid": 15}, process(16, name="other.exe"), process(17, f'python "{root}\\server.py"'),
                process(18), process(19, f'python "{script}.old"'), process(20), process(22, parent=23), {"pid": 23, "born": 2300}]
        stopped = []

        def terminate(pid, born):
            if pid == 20:
                raise PermissionError
            stopped.append((pid, born))

        self.enterContext(patch.object(servers.config, "HERE", root))
        self.enterContext(patch.object(servers, "_snapshot", return_value=rows))
        self.enterContext(patch.object(servers, "_terminate", terminate))
        with patch.object(servers.sys, "platform", "win32"):
            servers.scan()
        _, raw = self.request("/api/update")
        self.assertEqual(json.loads(raw)["strayServers"], [10, 11, 18, 20, 22])
        path = "/api/stray-servers/stop"
        self.request(path, {}, auth=False, expected=403)
        self.request(path, {}, expected=403)
        self.assertEqual(stopped, [])
        rows[:] = [process(10, born=1010), process(11), process(18, parent=11), process(20), process(21)]
        with patch.object(self.web.peers, "browser_peer", return_value=True):
            _, raw = self.request(path, {"pid": 21}, headers={"Sec-Fetch-Site": "same-origin"})
        self.assertEqual(stopped, [(11, 1100)])
        self.assertEqual(json.loads(raw)["strayServers"], [20])
