"""The lazy built-in ``experiments`` plugin: lazy loading, no fleet/DAG coupling, persistence, comparison, concurrency."""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
PLUGIN_SRC = ROOT / "board" / "plugins" / "builtin" / "experiments.py"

PROBE = r"""
import json, os, sys
sys.path.insert(0, sys.argv[1])
from board import plugins
reg = plugins.PluginRegistry()
plugins.ensure_builtins_registered(reg)
watched = ["board.plugins.builtin.experiments", "board.experiments", "board.fleet", "board.dag_dispatch"]
out = {"registered": "experiments" in reg.list_ids()}
out["after_register"] = [m for m in watched if m in sys.modules]
reg.list_ids()
reg.is_enabled("experiments")
out["spec_ops"] = [op["name"] for op in reg._records["experiments"].plugin.describe()["operations"]]
out["after_view"] = [m for m in watched if m in sys.modules]
reg.set_enabled("experiments", True)
reg.run_action("experiments", "hypotheses", {})
out["after_use"] = [m for m in watched if m in sys.modules]
print("PROBE " + json.dumps(out))
"""


class ExperimentsPluginTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="board-exp-plugin-"))
        self.env = {**os.environ, "BOARD_DATA": str(self.tmp / "data"), "BOARD_SETTINGS": str(self.tmp / "none.json"),
                    "BOARD_DOTENV": "0"}
        os.environ["BOARD_DATA"] = self.env["BOARD_DATA"]
        os.environ["BOARD_SETTINGS"] = self.env["BOARD_SETTINGS"]
        os.environ["BOARD_DOTENV"] = "0"
        sys.path.insert(0, str(ROOT))
        from board import plugins
        from board.plugins.builtin import experiments as ep
        self.ep = ep
        self.ctx = plugins.PluginContext("experiments", data_root=self.tmp / "ctx")
        self.plugin = ep.ExperimentsPlugin()

    def act(self, action: str, **params):
        return self.plugin.handle_action(self.ctx, action, params)

    def seed(self) -> None:
        self.act("hypothesis_add", id="H1", statement="Model B beats model A", metric="pass_rate")
        self.act("setup_add", id="ma", kind="model", settings={"model": "a"})
        self.act("setup_add", id="mb", kind="model", settings={"model": "b"})
        self.act("setup_add", id="t1", kind="task", name="Task one")

    def test_lazy_load_and_no_fleet_or_dag_coupling(self) -> None:
        settings = self.tmp / "settings.json"
        settings.write_text("{}", encoding="utf-8")
        self.env["BOARD_SETTINGS"] = str(settings)
        proc = subprocess.run([sys.executable, "-I", "-c", PROBE, str(ROOT)], env=self.env, capture_output=True, text=True,
                              timeout=120, cwd=str(self.tmp))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(next(ln for ln in proc.stdout.splitlines() if ln.startswith("PROBE "))[6:])
        self.assertTrue(out["registered"])
        self.assertIn("compare", out["spec_ops"])
        self.assertEqual(out["after_register"], [], "registering must not import the plugin")
        self.assertEqual(out["after_view"], [], "listing, toggling state and the static CLI spec of a disabled plugin must not import it")
        self.assertEqual(out["after_use"], ["board.plugins.builtin.experiments"],
                         "first use loads only the plugin: no board.experiments package, fleet or DAG dispatch")

    def test_source_has_no_fleet_or_dag_imports(self) -> None:
        src = PLUGIN_SRC.read_text(encoding="utf-8")
        for needle in ("fleet", "dag_dispatch", "from ..experiments", "from .. import experiments", "HttpDagAdapter"):
            self.assertNotIn(needle, src.replace("``board.fleet``", "").replace("board.fleet", ""), needle)

    def test_manifest_is_off_by_default_and_matches_lazy_stub(self) -> None:
        from board import plugins
        from board.plugins.builtin import manifests
        from board.plugins.registry import LazyPlugin
        reg = plugins.PluginRegistry(data_root=self.tmp / "reg")
        plugins.ensure_builtins_registered(reg)
        stub = reg._records["experiments"].plugin
        self.assertIsInstance(stub, LazyPlugin)
        self.assertFalse(reg.is_loaded("experiments"))
        self.assertFalse(reg.is_enabled("experiments"))
        self.assertIs(self.plugin.manifest, manifests.EXPERIMENTS)
        with self.assertRaises(RuntimeError):
            reg.run_action("experiments", "hypotheses", {})
        self.assertFalse(reg.is_loaded("experiments"))

    def test_hypotheses_setups_trajectories_roundtrip_on_disk(self) -> None:
        self.seed()
        self.act("trajectory_record", hypothesis="H1", arm="A", model="ma", task="t1", passed=False, turns=5, latency_s=10,
                 cost_usd=1.0, tokens=100, steps=["plan", "edit"])
        self.act("hypothesis_update", id="H1", status="supported", notes="B wins")
        on_disk = json.loads(self.ctx.data_file.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["hypotheses"]["H1"]["status"], "supported")
        self.assertEqual(on_disk["trajectories"][0]["steps"], ["plan", "edit"])
        self.assertEqual([s["id"] for s in self.act("setups", kind="model")["setups"]], ["ma", "mb"])
        self.assertEqual(self.act("hypotheses", status="open")["hypotheses"], [])
        self.assertEqual(self.plugin.status(self.ctx)["trajectories"], 1)
        self.assertIn("1 hypotheses", self.plugin.card(self.ctx)["headline"])

    def test_compare_reports_per_arm_metrics_and_deltas(self) -> None:
        self.seed()
        for passed, arm, cost in [(True, "A", 1.0), (False, "A", 1.0), (True, "B", 2.0), (True, "B", 2.0), (True, "B", 2.0)]:
            self.act("trajectory_record", hypothesis="H1", arm=arm, passed=passed, turns=4, latency_s=2, cost_usd=cost, tokens=10)
        res = self.act("compare", hypothesis="H1", baseline="A")
        self.assertEqual(res["baseline"], "A")
        self.assertEqual(res["arms"]["A"]["pass_rate"], 0.5)
        self.assertEqual(res["arms"]["B"]["pass_rate"], 1.0)
        self.assertEqual(res["arms"]["B"]["cost_per_pass_usd"], 2.0)
        self.assertEqual(res["deltas"]["B"]["pass_rate"], 0.5)
        self.assertEqual(self.act("compare", hypothesis="H1")["baseline"], "B")     # default: the arm with most trajectories

    def test_bad_input_is_refused(self) -> None:
        self.seed()
        bad = [("hypothesis_add", {"id": "H1", "statement": "dup"}), ("hypothesis_add", {"id": "bad id", "statement": "x"}),
               ("hypothesis_add", {"id": "H2", "statement": ""}), ("hypothesis_update", {"id": "H1", "status": "won"}),
               ("setup_add", {"id": "x", "kind": "gpu"}), ("setup_add", {"id": "x", "kind": "model", "settings": {"k": [1]}}),
               ("trajectory_record", {"hypothesis": "nope", "arm": "A", "passed": True}),
               ("trajectory_record", {"hypothesis": "H1", "arm": "A", "passed": "yes"}),
               ("trajectory_record", {"hypothesis": "H1", "arm": "A", "passed": True, "cost_usd": -1}),
               ("trajectory_record", {"hypothesis": "H1", "arm": "A", "passed": True, "model": "t1"}),
               ("compare", {"hypothesis": "nope"}), ("__init__", {}), ("nonsense", {})]
        for action, params in bad:
            with self.assertRaises(ValueError, msg=action + str(params)):
                self.act(action, **params)

    def test_trajectories_are_bounded_and_text_is_sanitized(self) -> None:
        self.seed()
        self.ep.MAX_TRAJECTORIES = 5
        try:
            for i in range(8):
                self.act("trajectory_record", hypothesis="H1", arm=f"A{i}", passed=True, steps=["x\x00y" + "z" * 1000])
        finally:
            self.ep.MAX_TRAJECTORIES = 2000
        rows = self.act("trajectories")["trajectories"]
        self.assertEqual([r["arm"] for r in rows], [f"A{i}" for i in range(3, 8)])
        self.assertEqual(rows[0]["steps"][0][:3], "xyz")
        self.assertEqual(len(rows[0]["steps"][0]), 300)

    def test_concurrent_writers_lose_nothing(self) -> None:
        self.seed()
        errors: list[BaseException] = []

        def worker(n: int) -> None:
            try:
                for i in range(10):
                    self.act("trajectory_record", hypothesis="H1", arm=f"w{n}", passed=bool(i % 2))
                self.act("hypothesis_add", id=f"C{n}", statement="concurrent")
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertEqual(errors, [])
        self.assertEqual(len(self.act("trajectories", limit=500)["trajectories"]), 80)
        self.assertEqual(len(self.act("hypotheses")["hypotheses"]), 9)


if __name__ == "__main__":
    unittest.main()
