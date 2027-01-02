"""Experiment DAG dispatch, federation adapters and Swing-Big bundle / ablation specs, against live fixture boards.

The live cases launch two isolated server.py boards (fixture agent, own BOARD_DATA each, fake gh) through the
experiment fleet and drive them only over HTTP, as a standalone plugin would.
"""
from __future__ import annotations

import datetime
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]
TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-exp-dag-"))
os.environ["BOARD_DATA"] = str(TMP / "data")
os.environ["BOARD_SETTINGS"] = str(TMP / "no-settings.json")
os.environ["BOARD_DOTENV"] = "0"
sys.path.insert(0, str(ROOT))

from board import plugins
from board.experiments import (
    AdapterError,
    ExperimentDispatchAdapter,
    ExperimentPluginBridge,
    FederatedExperimentAdapter,
    HttpDagAdapter,
    build_dag_payload,
    compute_arm_summary,
    fleet as exp_fleet,
    generate_ablation_specs,
    load_spec,
    run_dag_experiment,
    spec_from_dict,
    validate_spec,
)

BUDGET = {"usd": 0.0, "window_share": 0.0, "gh_calls": 0, "boards": 2, "hours": 1.0}


def bundle_raw(**over: Any) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "id": "E-301",
        "title": "Swing-big bundle of model and effort",
        "hypothesis": "The bigger model at high effort passes more tasks per dollar than the small model at low effort",
        "design": "bundle",
        "bundle_factors": ["model", "effort"],
        "arms": {
            "small": {"engine": "fixture-agent", "model": "fixture-small/turns:1", "effort": "low", "size": "small"},
            "big": {"engine": "fixture-agent", "model": "fixture-large/turns:1", "effort": "high", "size": "small"},
        },
        "workload": {"task_count": 2, "repeats": 1},
        "primary": "pass rate",
        "rule": "confirm if big wins more pairs",
        "budget": dict(BUDGET),
        "case_study": True,
    }
    raw.update(over)
    return raw


class BundleSpecTests(unittest.TestCase):
    def test_bundle_spec_validates_and_single_factor_specs_are_unchanged(self) -> None:
        spec = spec_from_dict(bundle_raw())
        self.assertEqual((spec.design, spec.bundle_factors), ("bundle", ["model", "effort"]))
        self.assertEqual(validate_spec(spec, blocked_names=[]), [])
        inferred = spec_from_dict(bundle_raw(design=None, bundle_factors=None, factor={"bundle": ["model", "effort"]}))
        self.assertEqual((inferred.design, inferred.bundle_factors), ("bundle", ["model", "effort"]))
        self.assertEqual(validate_spec(inferred, blocked_names=[]), [])
        for shipped in sorted((ROOT / "docs" / "experiments").glob("*/spec.yaml")):
            self.assertEqual(load_spec(shipped).design, "single_factor", shipped)

    def test_bundle_rejects_undeclared_drift_too_few_factors_and_no_variation(self) -> None:
        arms = bundle_raw()["arms"]
        drift = {"small": dict(arms["small"]), "big": {**arms["big"], "size": "large"}}
        errs = validate_spec(spec_from_dict(bundle_raw(arms=drift)), blocked_names=[])
        self.assertTrue(any("differ outside bundle" in e and "'size'" in e for e in errs), errs)
        errs = validate_spec(spec_from_dict(bundle_raw(bundle_factors=["model"])), blocked_names=[])
        self.assertTrue(any("at least two bundle_factors" in e for e in errs), errs)
        same = {"small": dict(arms["small"]), "big": dict(arms["small"])}
        errs = validate_spec(spec_from_dict(bundle_raw(arms=same)), blocked_names=[])
        self.assertTrue(any("vary at least one bundled factor" in e for e in errs), errs)
        self.assertEqual(validate_spec(spec_from_dict(bundle_raw(id="AA-301", arms=same)), blocked_names=[]), [])
        errs = validate_spec(spec_from_dict(bundle_raw(design="grid")), blocked_names=[])
        self.assertTrue(any("invalid design" in e for e in errs), errs)
        single = bundle_raw(design="single_factor", factor={"setting": "model"})
        self.assertTrue(any("bundle_factors apply only" in e for e in validate_spec(spec_from_dict(single), blocked_names=[])))

    def test_every_ablation_spec_passes_strict_validation_from_disk(self) -> None:
        arms = bundle_raw()["arms"]
        three = {"small": {**arms["small"], "prompt_template": "{prompt}"},
                 "big": {**arms["big"], "prompt_template": "Think first.\n{prompt}"}}
        spec = spec_from_dict(bundle_raw(bundle_factors=["model", "effort", "prompt_template"], arms=three))
        self.assertEqual(validate_spec(spec, blocked_names=[]), [])
        out = generate_ablation_specs(spec, winner_arm="big")
        self.assertEqual([s["id"] for s in out], ["A-001", "A-002", "A-003"])
        folder = TMP / "ablations"
        folder.mkdir(exist_ok=True)
        for item, factor in zip(out, ["model", "effort", "prompt_template"], strict=True):
            path = folder / f"{item['id']}.json"
            path.write_text(json.dumps(item), encoding="utf-8")
            loaded = load_spec(path)
            self.assertEqual(validate_spec(loaded, blocked_names=[]), [], item)
            self.assertEqual((loaded.parent, loaded.design, loaded.factor), ("E-301", "single_factor", {"setting": factor}))
            ablated = loaded.arms[f"ablate_{factor}"]
            self.assertEqual(ablated[factor], three["small"][factor])
            self.assertEqual({k: v for k, v in ablated.items() if k != factor},
                             {k: v for k, v in three["big"].items() if k != factor})
        partial = generate_ablation_specs(spec_from_dict(bundle_raw(arms={
            "small": arms["small"], "big": {**arms["big"], "effort": "low"}})), winner_arm="big", id_prefix="AB")
        self.assertEqual([(s["id"], s["ablates"]) for s in partial], [("AB-001", "model")])
        with self.assertRaises(ValueError):
            generate_ablation_specs(spec, winner_arm="big", id_prefix="a1")

    def test_third_arm_wins_complete_bundle_only(self) -> None:
        raw = bundle_raw(budget={**BUDGET, "boards": 3})
        raw["arms"]["third"] = {**raw["arms"]["big"], "model": "fixture-third"}
        spec = spec_from_dict(raw)
        tasks = [{"id": str(i)} for i in range(6)]

        class ArithmeticAdapter:
            def build_arm_dag(self, spec, name, cfg, tasks):
                return {"arm": name}

            def dispatch_arm(self, dag, *, dry_run):
                return dag

            def collect_arm_results(self, receipt, *, timeout_s):
                return [{"task_id": task["id"], "passed": receipt["arm"] == "third"}
                        for task in receipt["tasks"] if task["id"] != missing or receipt["arm"] != "third"]

        for missing in ("", "5"):
            result = run_dag_experiment(spec, tasks, adapter=ArithmeticAdapter(), ledger_path=TMP / "three.jsonl")
            self.assertEqual(result.verdict, "inconclusive", result.reason)
            stats = result.numbers["comparisons"]["third"]
            if missing:
                self.assertEqual(stats["pairs"], 5)
                self.assertNotIn("ablation_manifest", result.numbers)
                continue
            self.assertEqual(stats["verdict"], "confirmed")
            manifest = result.numbers["ablation_manifest"]
            self.assertEqual((manifest["winner"], manifest["baseline"]), ("third", "small"))
            self.assertEqual([s["ablates"] for s in manifest["specs"]], ["model", "effort"])
            for followup in manifest["specs"]:
                self.assertEqual(validate_spec(spec_from_dict(followup), blocked_names=[]), [])

    def test_arm_summary_numbers(self) -> None:
        rows = [
            {"passed": True, "turns": 2, "decisions": 1, "latency_s": 10.0, "cost_usd": 0.5, "tokens": 100},
            {"passed": False, "turns": 1, "decisions": 3, "latency_s": 30.0, "cost_usd": 0.25, "tokens": 50},
            {"passed": True, "turns": 3, "decisions": 2, "latency_s": 20.0, "cost_usd": 0.25, "tokens": 25},
        ]
        s = compute_arm_summary(rows)
        self.assertEqual((s["tasks_total"], s["tasks_passed"], s["pass_rate"]), (3, 2, 0.6667))
        self.assertEqual((s["mean_turns"], s["mean_decisions_per_thread"]), (2.0, 2.0))
        self.assertEqual((s["median_latency_s"], s["mean_latency_s"]), (20.0, 20.0))
        self.assertEqual((s["total_cost_usd"], s["cost_per_pass_usd"], s["tokens_total"]), (1.0, 0.5, 175))
        self.assertIsNone(compute_arm_summary([{"passed": False}])["cost_per_pass_usd"])


class DagPlanAndGuardTests(unittest.TestCase):
    def test_production_ports_are_refused_unless_explicitly_allowed(self) -> None:
        for url in ("http://127.0.0.1:7820", "http://localhost:7821/", "http://[::1]:7820"):
            with self.assertRaises(AdapterError):
                HttpDagAdapter(url)
            self.assertEqual(HttpDagAdapter(url, allow_live_board=True).base_url, url.rstrip("/"))
        HttpDagAdapter("http://127.0.0.1:7955")
        with self.assertRaises(AdapterError):
            HttpDagAdapter("ftp://127.0.0.1:7955")

    def test_dag_payload_carries_arm_settings_waves_edges_and_targets(self) -> None:
        arms = bundle_raw()["arms"]
        spec = spec_from_dict(bundle_raw(arms={
            "small": {**arms["small"], "prompt_prefix": "Be brief.", "max_wave_width": 1},
            "big": {**arms["big"], "prompt_prefix": "Be brief.", "max_wave_width": 1},
        }))
        tasks = [{"id": "t1", "prompt": "one"}, {"id": "t2", "prompt": "two"}, {"id": "t3", "prompt": "three", "depends_on": ["t1"]}]
        dag = build_dag_payload(spec, "big", spec.arms["big"], tasks)
        self.assertEqual(dag["waves"], 3)
        by = {n["task_id"]: n for n in dag["nodes"]}
        self.assertEqual([by[t]["wave"] for t in ("t1", "t2", "t3")], [0, 1, 2])
        self.assertEqual(by["t3"]["depends_on"], ["big:t1"])
        self.assertEqual((by["t1"]["model"], by["t1"]["effort"], by["t1"]["engine"]), ("fixture-large/turns:1", "high", "fixture-agent"))
        self.assertTrue(by["t2"]["first_message"].startswith("Be brief.\n\ntwo"))
        with self.assertRaises(AdapterError):
            build_dag_payload(spec, "big", spec.arms["big"], [{"id": "a", "depends_on": ["b"]}, {"id": "b", "depends_on": ["a"]}])

    def test_plugin_bridge_manifest_is_a_valid_board_plugin_manifest_and_actions_work(self) -> None:
        bridge = ExperimentPluginBridge()
        norm = plugins.validate_manifest(bridge.manifest_dict(), require_entry=False)
        self.assertEqual(norm["id"], "experiment-engine")
        self.assertEqual(norm["capabilities"], ["experiments.dag", "experiments.federated", "experiments.ablation"])
        self.assertTrue(bridge.handle_action("check", {"spec": bundle_raw()})["ok"])
        plan = bridge.handle_action(None, "plan_dag", {"spec": bundle_raw(), "tasks": [{"id": "t1", "prompt": "x"}]})
        self.assertEqual(sorted(plan["dags"]), ["big", "small"])
        self.assertEqual([s["id"] for s in bridge.handle_action("ablate", {"spec": bundle_raw(), "winner": "big"})["specs"]],
                         ["A-001", "A-002"])
        self.assertEqual(bridge.handle_action("summary", {"task_results": [{"passed": True}]})["summary"]["pass_rate"], 1.0)
        with self.assertRaises(ValueError):
            bridge.handle_action("launch", {})
        self.assertIsInstance(HttpDagAdapter(""), ExperimentDispatchAdapter)

    def test_cli_ablate_and_run_dag_dry_run(self) -> None:
        folder = TMP / "cli"
        folder.mkdir(exist_ok=True)
        spec_path = folder / "spec.json"
        spec_path.write_text(json.dumps(bundle_raw()), encoding="utf-8")
        tasks_path = folder / "tasks.json"
        tasks_path.write_text(json.dumps([{"id": "t1", "prompt": "one"}, {"id": "t2", "prompt": "two"}]), encoding="utf-8")
        cli = [sys.executable, "-I", str(ROOT / "scripts" / "experiment.py"), "--data", str(folder / "ledger")]
        done = subprocess.run([*cli, "ablate", str(spec_path), "--winner", "big", "--out-dir", str(folder / "abl")],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["count"], 2)
        for path in sorted((folder / "abl").glob("*.json")):
            self.assertEqual(validate_spec(load_spec(path), blocked_names=[]), [], path)
        done = subprocess.run([*cli, "run-dag", str(spec_path), "--tasks", str(tasks_path), "--dry-run"],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        res = json.loads(done.stdout)
        self.assertTrue(res["numbers"]["dry_run"])
        self.assertEqual(sorted(res["numbers"]["dags"]), ["big", "small"])
        self.assertEqual(res["numbers"]["tasks_started"], 0)
        refused = subprocess.run([*cli, "run-dag", str(spec_path), "--tasks", str(tasks_path), "--board-url", "http://127.0.0.1:7820"],
                                 capture_output=True, text=True, timeout=60)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("refusing production board port 7820", refused.stderr)


class LiveFederationTests(unittest.TestCase):
    home: pathlib.Path
    boards: list[dict[str, Any]]
    urls: dict[str, str]

    @classmethod
    def setUpClass(cls) -> None:
        cls.home = TMP / "fleet"
        cls.boards = exp_fleet.up(
            exp_id="E-302", arms={"b1": {}, "b2": {}}, fleet_home=cls.home, repo_root=ROOT,
            use_fixture=True, use_fake_gh=True, port_start=7950, port_end=7969,
        )
        cls.urls = {b["arm"]: f"http://127.0.0.1:{b['port']}" for b in cls.boards}
        cls.data = {b["arm"]: pathlib.Path(b["data_dir"]) for b in cls.boards}

    @classmethod
    def tearDownClass(cls) -> None:
        exp_fleet.down(cls.home, exp_id="E-302")

    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="dag-case-", dir=TMP))
        self.ledger = self.tmp / "experiments.jsonl"

    def adapter(self, arm: str, **kw: Any) -> HttpDagAdapter:
        return HttpDagAdapter(self.urls[arm], name=arm, poll_interval_s=0.3, **kw)

    def thread_ids(self, arm: str) -> set[str]:
        return set(self.adapter(arm)._state())

    def test_federated_arms_on_two_boards_via_threads_new_harvest_real_metrics(self) -> None:
        spec = spec_from_dict(bundle_raw())
        tasks = [{"id": "t1", "title": "first", "prompt": "Do the first step."},
                 {"id": "t2", "title": "second", "prompt": "Do the second step.", "depends_on": ["t1"]}]
        before = {a: self.thread_ids(a) for a in ("b1", "b2")}
        fed = FederatedExperimentAdapter(arm_adapters={"small": self.adapter("b1"), "big": self.adapter("b2")})
        res = run_dag_experiment(spec, tasks, adapter=fed, ledger_path=self.ledger, exp_dir=self.tmp / "exp", timeout_s=120)
        self.assertNotEqual(res.verdict, "invalid", res.reason)
        nums = res.numbers
        # each arm is placed wave by wave through the board's /api/threads/new
        self.assertEqual(nums["routes"], {"small": "threads/new", "big": "threads/new"})
        for arm, board in (("small", "b1"), ("big", "b2")):
            new = self.thread_ids(board) - before[board]
            self.assertEqual(set(nums["threads"][arm].values()), new, f"{arm} threads live on {board} only")
            summary = nums["arms"][arm]
            self.assertEqual((summary["tasks_total"], summary["tasks_passed"]), (2, 2), summary)
            self.assertGreaterEqual(summary["mean_turns"], 1.0)
            self.assertGreater(summary["mean_latency_s"], 0.0)
            self.assertGreater(summary["tokens_total"], 0)
            self.assertEqual(fed.spent_by_arm[arm], 0.0)
        state = self.adapter("b2")._state()
        big = nums["threads"]["big"]
        self.assertEqual(state[big["t1"]]["model"], "fixture-large/turns:1")
        self.assertEqual(state[big["t1"]]["effort"], "high")
        # the dependent task waited on its parent through start_when, and started only after it
        first_answer = next(m for m in self.adapter("b2")._messages(big["t1"]) if m.get("state") == "answered")
        answered_at = datetime.datetime.fromisoformat(first_answer["answeredAt"].replace("Z", "+00:00")).timestamp()
        self.assertGreaterEqual(state[big["t2"]]["firstStartedAt"], answered_at - 1.0)
        self.assertGreater(state[big["t2"]]["firstStartedAt"], state[big["t1"]]["firstStartedAt"] + 1.0)
        self.assertEqual((nums["ties"], nums["pairs"]), (2, 2))
        manifest = nums["ablation_manifest"]
        self.assertEqual(len(manifest["specs"]), 2)
        for item in manifest["specs"]:
            self.assertEqual(validate_spec(spec_from_dict(item), blocked_names=[]), [])
        self.assertTrue((self.tmp / "exp" / "result.yaml").is_file())
        rows = [json.loads(x) for x in self.ledger.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([r["status"] for r in rows], ["running", "decided"])

    def test_budget_stops_before_dispatch_and_between_arms(self) -> None:
        tasks = [{"id": "t1", "prompt": "Only step."}]
        before = {a: self.thread_ids(a) for a in ("b1", "b2")}
        fed = FederatedExperimentAdapter(arm_adapters={"small": self.adapter("b1"), "big": self.adapter("b2")})
        capped = spec_from_dict(bundle_raw(id="E-304", budget={**BUDGET, "boards": 1}))
        res = run_dag_experiment(capped, tasks, adapter=fed, ledger_path=self.ledger)
        self.assertEqual(res.verdict, "inconclusive")
        self.assertIn("boards 2 > 1", res.reason)
        self.assertEqual({a: self.thread_ids(a) - before[a] for a in ("b1", "b2")}, {"b1": set(), "b2": set()})
        # an hours cap that the first arm uses up: the second arm is never dispatched
        short = spec_from_dict(bundle_raw(id="E-305", budget={**BUDGET, "hours": 0.0002}))
        res = run_dag_experiment(short, tasks, adapter=fed, ledger_path=self.ledger, seed=0, timeout_s=120)
        self.assertEqual(res.verdict, "inconclusive")
        self.assertIn("hours", res.reason)
        first = res.numbers["arm_order"][0]
        self.assertEqual(list(res.numbers["arms"]), [first])
        grew = {a: len(self.thread_ids(a) - before[a]) for a in ("b1", "b2")}
        self.assertEqual(sorted(grew.values()), [0, 1], grew)

    def test_relay_signed_dispatch_without_cookie_and_unauthenticated_post_refused(self) -> None:
        key_file = self.data["b1"] / "runtime" / "relay-key"
        self.assertTrue(key_file.is_file())
        signed = self.adapter("b1", use_cookie=False, relay_via="exp-runner", relay_key_file=key_file)
        code, made = signed.request("POST", "/api/threads/new", {
            "title": "relay signed", "goal": "g", "first_message": "hi", "engine": "fixture-agent",
            "size": "small", "cloud": False, "where": "local"})
        self.assertEqual(code, 200, made)
        self.assertIn(made["thread"], self.thread_ids("b1"))
        with self.assertRaises(AdapterError):
            self.adapter("b1", use_cookie=False).request("POST", "/api/threads/new", {"title": "x"})

    def test_fixture_only_run_refuses_a_real_engine_arm_before_dispatch(self) -> None:
        arms = bundle_raw()["arms"]
        spec = spec_from_dict(bundle_raw(id="E-306", arms={"small": arms["small"], "big": {**arms["big"], "engine": "claude"}},
                                         bundle_factors=["model", "effort", "engine"]))
        before = self.thread_ids("b2")
        fed = FederatedExperimentAdapter(arm_adapters={"small": self.adapter("b1"), "big": self.adapter("b2")})
        res = run_dag_experiment(spec, [{"id": "t1", "prompt": "x"}], adapter=fed, ledger_path=self.ledger)
        self.assertEqual(res.verdict, "invalid")
        self.assertIn("claude", res.reason)
        self.assertEqual(self.thread_ids("b2") - before, set())


if __name__ == "__main__":
    unittest.main()
