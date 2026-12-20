"""A call an agent makes to a route of the board that is open to agents is no step about credentials (the board's own
page and routes are the user's; the ones open to agents are not). The orchestrator's own call that closes threads once
became the user's card "changing or reading out credentials". The list of open routes in board/policy.py and the one in
board/web.py (AGENT_PATHS, AGENT_READS) are kept together here.
Run:  python -I tests\\test_board_own_routes.py
"""
import os
import pathlib
import sys
import tempfile
import unittest

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-own-routes-"))
os.environ["BOARD_DATA"] = str(TMP)
HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
for _name in [n for n in sys.modules if n == "board" or n.startswith("board.")]:
    del sys.modules[_name]
from board import config, policy, web

PERMISSION_BRIDGE = ("/api/perm/ask", "/api/perm/peek", "/api/perm/trunk-ownership")      # asked by the bridge and the hook, never by a shell command


class OwnRoutes(unittest.TestCase):
    def setUp(self):
        old = os.environ.get("BOARD_PORT")
        self.addCleanup(lambda: os.environ.pop("BOARD_PORT") if old is None else os.environ.update(BOARD_PORT=old))
        os.environ["BOARD_PORT"] = str(config.PORT)
        self.url = f"http://127.0.0.1:{config.PORT}"

    def python_call(self, route, header="X-Board-Token"):
        return (f"cd C:/work/orch && python -I -c \"import json,urllib.request as u; r=u.Request('{self.url}{route}', "
                "data=json.dumps({'threads': ['T1', 'T2']}).encode(), "
                f"headers={{'Content-Type': 'application/json', 'Origin': '{self.url}', '{header}': 'abc'}}); "
                "print(u.urlopen(r).read())\"")

    def test_the_orchestrators_call_that_closes_threads_is_nobodys_step(self):
        for header in ("X-Board-Token", "Authorization"):
            with self.subTest(header=header):
                cmd = self.python_call("/api/threads/discard", header)
                self.assertEqual(policy.board_own(cmd), [])
                self.assertEqual(policy.command_verdict(cmd, "C:/work/orch").action, "none")

    def test_every_route_open_to_agents_passes_the_policy_in_a_curl_and_in_python(self):
        routes = sorted((web.AGENT_PATHS | web.AGENT_READS) - set(PERMISSION_BRIDGE))
        for route in routes:
            with self.subTest(route=route):
                curl = f'curl -s -X POST {self.url}{route} -H "Origin: {self.url}" --data-binary @b.json'
                self.assertEqual(policy.board_own(curl), [], route)
                self.assertEqual(policy.board_own(self.python_call(route)), [], route)

    def test_the_routes_that_are_the_users_stay_the_users(self):
        for route in ("/api/policy", "/api/permission", "/api/settings", "/api/threads/accept", "/api/perm/answer", *PERMISSION_BRIDGE):
            with self.subTest(route=route):
                cmd = self.python_call(route)
                self.assertEqual([c for c, _ in policy.board_own(cmd)], ["change-credentials"], route)

    def test_a_longer_route_name_is_not_the_open_one(self):
        for route in ("/api/threads/discard-all", "/api/send/other", "/api/threads/hold/x"):
            with self.subTest(route=route):
                self.assertEqual([c for c, _ in policy.board_own(self.python_call(route))], ["change-credentials"], route)


if __name__ == "__main__":
    unittest.main()
