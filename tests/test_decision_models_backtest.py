"""Pluggable fast decision models and the historic backtest, against a real HTTP server and a real board data folder.

The hosted model is stood in for by a loopback HTTP server that speaks Jev's documented wire API (POST /systemone with
a Bearer key, answers[question].choice/probabilities/confidence), so the provider's real urllib transport, the
secret resolution through board.keyhole and the backtest script (run as its own process) are exercised for real. The
data folder holds a real decisions.jsonl and a real SQLite board.db, and the test proves they are left byte-identical.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, ClassVar

TMP = pathlib.Path(tempfile.mkdtemp(prefix="board-decision-models-"))
os.environ.setdefault("BOARD_DATA", str(TMP / "board-data"))
os.environ.setdefault("BOARD_DOTENV", "0")
(TMP / "board-data").mkdir(parents=True, exist_ok=True)
HERE = pathlib.Path(__file__).resolve().parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from board import decision_models, decisions
from board.experiments import runner, spec

KEY_ENV = "BOARD_TEST_DECISION_MODEL_KEY"
KEY = "test-key-not-a-secret"
SCRIPT = HERE / "scripts" / "backtest_decisions.py"


class FakeJev(BaseHTTPRequestHandler):
    """Jev's wire shape: the choice follows words in the situation, so agreement with history is predictable."""

    seen: ClassVar[list[dict[str, Any]]] = []
    status: ClassVar[int] = 200
    redirect: ClassVar[str] = ""

    def log_message(self, *a: Any) -> None:
        pass

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
        type(self).seen.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
        if type(self).redirect and self.path.endswith("/systemone"):
            self.send_response(307)
            self.send_header("Location", type(self).redirect)
            self.end_headers()
            return
        if type(self).status != 200:
            self.send_response(type(self).status)
            self.end_headers()
            return
        state = json.dumps(body["state"]).lower()
        choice = "ask-user" if "approval" in state else "complete" if "goal reached: yes" in state else "continue"
        qid = next(iter(body["questions"]))
        probs = {k: (0.9 if k == choice else 0.1 / (len(body["questions"][qid]["criteria"]) - 1))
                 for k in body["questions"][qid]["criteria"]}
        out = json.dumps({"model": body["model"], "answers": {qid: {"type": "choice", "choice": choice,
                                                                     "probabilities": probs, "confidence": 0.9}}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


def serve() -> tuple[ThreadingHTTPServer, str]:
    FakeJev.seen, FakeJev.status, FakeJev.redirect = [], 200, ""
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeJev)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/v1"


def make_data(root: pathlib.Path) -> pathlib.Path:
    """A board data folder: 6 engine decisions (one later returned), noise entries, and their runs in board.db."""
    data = root / "data"
    data.mkdir(parents=True)
    rows = [  # (thread, run, logged kind, summary goal_reached, needs, answer)
        ("T1", "m1", "continue", "no", "", "Tests still failing in parser."),
        ("T2", "m2", "complete", "yes", "", "All done, PR merged."),
        ("T3", "m3", "ask-user", "no", "approval to deploy", "Ready; deploy needs owner approval."),
        ("T4", "m4", "continue", "no", "", "Halfway through the migration."),
        ("T5", "m5", "review", "yes", "", "Change is ready."),
        ("T6", "m6", "park", "no", "", "Waiting on upstream release."),
    ]
    lines = [{"thread": "BOARD", "decision": "redecide", "source": "user", "at": "2026-12-01T00:00:00Z"}]
    for i, (tid, run, kind, goal, needs, _) in enumerate(rows):
        lines.append({"thread": tid, "decision": kind, "source": "engine", "id": f"D{i}", "at": f"2026-12-0{i + 2}T10:00:00Z",
                      "reason": f"LOGGED-REASON-{i}", "message": f"LOGGED-MESSAGE-{i}", "engine_secs": 10.0 + i,
                      "cost_usd": 0.05, "messageId": run,
                      "inputs": {"run": run, "done": "work", "left": "", "needs": needs, "goal_reached": goal}})
    lines.append({"thread": "T6", "decision": "park-returned", "source": "rule", "at": "2026-12-07T10:05:00Z"})
    (data / "decisions.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")
    with closing(sqlite3.connect(data / "board.db")) as con, con:
        con.execute("CREATE TABLE messages (id TEXT PRIMARY KEY, thread_id TEXT, seq INTEGER NOT NULL, state TEXT, "
                    "created_at TEXT, body_json TEXT NOT NULL)")
        for seq, (tid, run, _, goal, _, answer) in enumerate(rows):
            text = f"{answer}\nGOAL REACHED: {goal}"
            con.execute("INSERT INTO messages VALUES (?,?,?,?,?,?)",
                        (run, tid, seq, "answered", "2026-12-01", json.dumps({"id": run, "answer": text})))
    return data


def digest(folder: pathlib.Path) -> dict[str, str]:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(folder.iterdir())}


class JevProviderOverHttp(unittest.TestCase):
    def setUp(self) -> None:
        self.srv, self.url = serve()
        os.environ[KEY_ENV] = KEY
        self.addCleanup(self.srv.shutdown)
        self.addCleanup(os.environ.pop, KEY_ENV, None)

    def provider(self, **kw: Any) -> decision_models.DecisionModelProvider:
        cfg = {"secret_ref": f"env://{KEY_ENV}", "base_url": self.url, "usd_per_call": 0.001, **kw}
        return decision_models.build_provider("jev", cfg, environ={})

    def test_without_consent_nothing_leaves_the_machine(self):
        res = self.provider().decide(decision_models.DecisionRequest(situation="deploy needs approval"))
        self.assertEqual((res.choice, res.escalate), ("", True))
        self.assertIn("consent", res.error)
        self.assertEqual(FakeJev.seen, [])

    def test_consent_sends_the_choice_question_and_returns_a_checked_answer(self):
        p = self.provider(consent=True)
        res = p.decide(decision_models.DecisionRequest(situation={"needs": "approval to push"}))
        self.assertEqual((res.choice, res.escalate, res.error, res.model), ("ask-user", True, "", decision_models.JEV_MODEL))
        self.assertAlmostEqual(res.confidence or 0, 0.9)
        self.assertEqual(res.usd, 0.001)
        sent = FakeJev.seen[0]
        self.assertEqual((sent["path"], sent["auth"]), ("/v1/systemone", f"Bearer {KEY}"))
        self.assertEqual(set(sent["body"]["questions"]["next_step"]["criteria"]), set(decision_models.ENGINE_OPTIONS))
        self.assertNotIn(KEY, repr(p))
        ok = p.decide(decision_models.DecisionRequest(situation="still failing tests"))
        self.assertEqual((ok.choice, ok.escalate), ("continue", False))

    def test_env_flag_counts_as_consent(self):
        p = decision_models.build_provider("jev", {"secret_ref": f"env://{KEY_ENV}", "base_url": self.url},
                                           environ={decision_models.CONSENT_ENV: "1"})
        self.assertEqual(p.decide(decision_models.DecisionRequest(situation="x")).choice, "continue")

    def test_server_error_and_plaintext_key_fail_closed(self):
        FakeJev.status = 503
        res = self.provider(consent=True).decide(decision_models.DecisionRequest(situation="x"))
        self.assertEqual((res.choice, res.escalate, res.error), ("", True, "HTTP 503"))
        plain = self.provider(consent=True, secret_ref=KEY).decide(decision_models.DecisionRequest(situation="x"))
        self.assertIn("secret reference", plain.error)
        self.assertNotIn(KEY, plain.error)

    def test_plain_http_is_refused_off_loopback(self):
        for url in ("http://example.invalid/v1", "http://localhost.example.invalid/v1", "http://127.0.0.1.example.invalid/v1",
                    "http://localhost@example.invalid/v1", "ftp://127.0.0.1/v1"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                decision_models.JevHttpProvider(base_url=url)
        decision_models.JevHttpProvider(base_url="https://api.example.invalid/v1")

    def test_a_redirect_is_not_followed_so_the_key_stays_with_the_configured_host(self):
        FakeJev.redirect = self.url + "/elsewhere"
        res = self.provider(consent=True).decide(decision_models.DecisionRequest(situation="x"))
        self.assertEqual((res.choice, res.escalate, res.error), ("", True, "HTTP 307"))
        self.assertEqual([s["path"] for s in FakeJev.seen], ["/v1/systemone"])     # nothing sent to the new location

    def test_credentials_in_the_situation_are_redacted_before_sending(self):
        token = "ghp_" + "a1B2" * 6
        self.provider(consent=True).decide(decision_models.DecisionRequest(
            situation={"agent_answer": f"pushed with {token}; api_key=abcdef123456 done"}))
        sent = json.dumps(FakeJev.seen[0]["body"]["state"])
        self.assertNotIn(token, sent)
        self.assertNotIn("abcdef123456", sent)
        self.assertIn("<secret>", sent)
        self.assertIn("done", sent)


class CogitAndSettings(unittest.TestCase):
    def test_cogit_plugin_answer_is_checked_against_the_options(self):
        class Plugin:
            model = "cogit-decisions-test"

            def decide(self, wire: dict[str, Any]) -> dict[str, Any]:
                assert wire["questions"]["next_step"]["type"] == "choice"
                return {"answers": {"next_step": {"choice": "review", "confidence": 0.3}}}

        res = decision_models.build_provider("cogit", {"min_confidence": 0.5}, plugin=Plugin()).decide(
            decision_models.DecisionRequest(situation="ready"))
        self.assertEqual((res.choice, res.escalate, res.model), ("review", True, "cogit-decisions-test"))  # low confidence

        class Wrong:
            def predict(self, wire: dict[str, Any]) -> dict[str, Any]:
                return {"choice": "deploy-now"}
        bad = decision_models.CogitPluginProvider(Wrong()).decide(decision_models.DecisionRequest(situation="x"))
        self.assertEqual((bad.choice, bad.escalate), ("", True))

    def test_cogit_decisions_plugin_gets_separate_arguments_and_legacy_callables_the_dict(self):
        calls: list[tuple[Any, ...]] = []

        class DecisionsPlugin:
            def decide(self, situation: Any, options: dict[str, str], instructions: str = "", **_: Any) -> dict[str, Any]:
                calls.append((situation, options, instructions))
                return {"choice": "review", "confidence": 0.9}

        res = decision_models.CogitPluginProvider(DecisionsPlugin()).decide(
            decision_models.DecisionRequest(situation={"done": "work"}, instructions="pick one"))
        self.assertEqual((res.choice, res.error), ("review", ""))
        self.assertEqual(calls[0][0], {"done": "work"})
        self.assertIn("continue", calls[0][1])
        self.assertEqual(calls[0][2], "pick one")

    def test_structured_pre_brake_facts_and_option_rules_reach_the_wire_exactly(self):
        facts = {"closing_lines_ok": True, "has_pr": True, "pr_state": "open", "ci_green": "false", "review_verdict": "PASS",
                 "last_run_exit_ok": True, "turn_count": 7, "owner_question_present": False, "stray": "dropped"}
        srv, url = serve()
        self.addCleanup(srv.shutdown)
        os.environ[KEY_ENV] = KEY
        self.addCleanup(os.environ.pop, KEY_ENV, None)
        prov = decision_models.build_provider("jev", {"secret_ref": f"env://{KEY_ENV}", "base_url": url, "consent": True},
                                              environ={})
        FakeJev.seen.clear()
        res = prov.decide(decision_models.DecisionRequest(situation={"done": "work"}, facts=facts))
        self.assertEqual(res.error, "")
        state = FakeJev.seen[-1]["body"]["state"]
        self.assertEqual(list(state["facts"]), list(decision_models.FACT_KEYS))
        self.assertEqual(state["facts"], {"closing_lines_ok": True, "has_pr": True, "pr_state": "OPEN", "ci_green": False,
                                          "review_verdict": "pass", "last_run_exit_ok": True, "turn_count": 7,
                                          "owner_question_present": False})
        self.assertEqual(set(state["option_rules"]), set(decision_models.ENGINE_OPTIONS))
        unknown = decision_models.pre_brake_facts({"turn_count": True, "ci_green": "maybe"})
        self.assertEqual((unknown["turn_count"], unknown["ci_green"], unknown["review_verdict"]), (None, None, ""))
        plain = decision_models.DecisionRequest(situation={"done": "work"}).state()
        self.assertNotIn("facts", plain)

    def test_cogit_decisions_result_selected_option_is_read_and_configured_from_the_key(self):
        import dataclasses

        @dataclasses.dataclass
        class DecisionResultLike:
            selected_option: str
            confidence: float = 0.9

        class Plugin:
            configured: ClassVar[list[dict[str, Any]]] = []

            def configure(self, settings: dict[str, Any]) -> None:
                type(self).configured.append(settings)

            def decide(self, situation: Any, options: dict[str, str], **_: Any) -> DecisionResultLike:
                return DecisionResultLike(selected_option="continue" if situation.get("facts") else "park")

        env = {"TYPESAFE_API_KEY": "placeholder-value"}
        plain = decision_models.build_provider("cogit", {}, environ=env, plugin=Plugin())
        self.assertEqual(Plugin.configured, [])                     # not configured unless asked
        prov = decision_models.build_provider("cogit", {"consent": True}, environ=env, plugin=Plugin(), configure=True)
        self.assertEqual(Plugin.configured, [{"secret_ref": "env://TYPESAFE_API_KEY", "model": decision_models.JEV_MODEL,
                                              "base_url": decision_models.JEV_BASE_URL, "consent": True}])
        self.assertNotIn("placeholder-value", json.dumps(Plugin.configured))
        res = prov.decide(decision_models.DecisionRequest(situation={"done": "x"}, facts={"has_pr": False}))
        self.assertEqual((res.choice, res.error), ("continue", ""))
        self.assertEqual(plain.decide(decision_models.DecisionRequest(situation={"done": "x"})).choice, "park")
        Plugin.configured.clear()
        decision_models.build_provider("cogit", {}, environ={}, plugin=Plugin(), configure=True)
        self.assertEqual(Plugin.configured, [])                     # no key: nothing to configure

    def test_jev_cost_comes_from_input_tokens_when_the_api_sends_no_price(self):
        self.assertAlmostEqual(decision_models.jev_usd({"usage": {"input_tokens": 1_000_000}}, 0.5), 0.042)
        self.assertEqual(decision_models.jev_usd({"usage": {"input_tokens": 10}, "cost_usd": 0.01}, 0.5), 0.01)
        self.assertEqual(decision_models.jev_usd({}, 0.5), 0.5)
        self.assertIsNone(decision_models.jev_usd({"usage": {"input_tokens": True}}, None))

    def test_engine_stays_the_default_and_the_provider_is_opt_in(self):
        self.assertIsNone(decisions.decision_model({}))
        self.assertIsNone(decisions.decision_model({"decision_model": {"backend": "jev"}}))
        self.assertIsNone(decisions.decision_model({"decision_model": {"enabled": True, "backend": "nope"}}))
        p = decisions.decision_model({"decision_model": {"enabled": True, "backend": "jev"}})
        self.assertIsInstance(p, decision_models.JevHttpProvider)
        self.assertIsInstance(p, decision_models.DecisionModelProvider)
        res = decisions.model_opinion(p, "anything")      # no consent in the settings: fails closed, no request
        self.assertEqual((res.choice, res.escalate), ("", True))


class HistoricBacktest(unittest.TestCase):
    def setUp(self) -> None:
        self.srv, self.url = serve()
        self.addCleanup(self.srv.shutdown)
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="backtest-", dir=TMP))
        self.data = make_data(self.root)
        self.out = self.root / "out"

    def run_script(self, *extra: str) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, KEY_ENV: KEY}
        return subprocess.run([sys.executable, "-I", str(SCRIPT), "--data", str(self.data), "--arms", "logged,jev",
                               "--consent", "--no-settings", "--secret-ref", f"env://{KEY_ENV}",
                               "--jev-base-url", self.url, "--jev-usd-per-call", "0.001", *extra],
                              capture_output=True, text=True, encoding="utf-8", env=env, timeout=120, cwd=str(self.root))

    def test_replays_history_read_only_and_reports_agreement_latency_and_cost(self):
        before = digest(self.data)
        done = self.run_script("--out-json", str(self.out / "r.json"), "--out-md", str(self.out / "r.md"), "--keep-results")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(digest(self.data), before, "the backtest changed the data folder")
        report = json.loads((self.out / "r.json").read_text(encoding="utf-8"))
        self.assertEqual((report["cases"], report["stood_cases"]), (6, 5))
        jev = report["arms"]["jev"]["metrics"]
        # T1, T2, T3, T4 agree (continue, complete, ask-user, continue); T5 review and T6 park do not
        self.assertEqual((jev["agreement"], jev["errors"]), (round(4 / 6, 4), 0))
        self.assertEqual(jev["escalation_accuracy"], round(5 / 6, 4))    # only T6 park was missed
        self.assertEqual(report["arms"]["logged"]["metrics"]["agreement"], 1.0)
        self.assertEqual(report["compare"]["jev"]["cost_ratio"], 50.0)    # $0.05 logged / $0.001
        self.assertIsNotNone(jev["latency_s"]["p95"])
        self.assertEqual(report["verdict"], "inconclusive")
        md = (self.out / "r.md").read_text(encoding="utf-8")
        self.assertIn("| jev | 66.7%", md)
        self.assertIn("50x", md)
        summary = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertEqual((summary["verdict"], summary["jev_cost_ratio"]), ("inconclusive", 50.0))
        sent = json.dumps([s["body"] for s in FakeJev.seen])
        self.assertEqual(len(FakeJev.seen), 6)
        self.assertIn("deploy needs owner approval", sent)                # the run answer from board.db
        self.assertIn('"facts"', sent)                                   # the structured pre-brake facts
        self.assertIn('"option_rules"', sent)
        self.assertNotIn("LOGGED-REASON", sent)                          # never the label or its explanation
        self.assertNotIn("LOGGED-MESSAGE", sent)

    def test_answers_are_found_by_uuid5_row_id_and_by_the_bodys_own_id(self):
        import uuid
        data = self.root / "uuid-data"
        data.mkdir()
        mids = ["abcdef0123", "0123456789"]
        rows = [json.dumps({"thread": f"T{i}", "decision": "continue", "source": "engine", "id": f"D{i}", "at": f"2026-12-0{i + 1}T10:00:00Z",
                            "messageId": m, "inputs": {"run": m}}) for i, m in enumerate(mids)]
        (data / "decisions.jsonl").write_text("\n".join(rows) + "\n", encoding="utf-8")
        with closing(sqlite3.connect(data / "board.db")) as con, con:
            con.execute("CREATE TABLE messages (id TEXT PRIMARY KEY, thread_id TEXT, seq INTEGER NOT NULL, state TEXT, "
                        "created_at TEXT, body_json TEXT NOT NULL)")
            for seq, m in enumerate(mids):
                con.execute("INSERT INTO messages VALUES (?,?,?,?,?,?)", (str(uuid.uuid5(uuid.NAMESPACE_URL, m)), f"T{seq}", seq,
                            "answered", "2026-12-01", json.dumps({"id": m, "answer": f"answer {m}"})))
        import importlib.util
        spec_ = importlib.util.spec_from_file_location("backtest_decisions", SCRIPT)
        assert spec_ and spec_.loader
        mod = importlib.util.module_from_spec(spec_)
        spec_.loader.exec_module(mod)
        self.assertEqual(mod.run_answers(data, mids), {m: f"answer {m}" for m in mids})

    def test_pre_brake_and_post_brake_agreement_are_scored_separately(self):
        import importlib.util
        spec_ = importlib.util.spec_from_file_location("backtest_decisions", SCRIPT)
        assert spec_ and spec_.loader
        mod = importlib.util.module_from_spec(spec_)
        spec_.loader.exec_module(mod)
        tainted = {"decision": "ask-user", "proposed": "continue", "taint_downgraded": {"classes": ["x"]}}
        self.assertEqual(mod.override_of(tainted), "taint")
        self.assertEqual(mod.override_of({"decision": "continue", "proposed": "complete",
                                          "reason": "guarded auto-accept refused (left): LEFT"}), "accept-guard")
        self.assertEqual(mod.override_of({"decision": "continue"}), "")
        cases = [{"truth": "ask-user", "truth_pre": "continue", "override": "taint", "outcome": "stood"},
                 {"truth": "complete", "truth_pre": "complete", "override": "", "outcome": "stood"}]
        m = mod.score(cases, [{"choice": "continue"}, {"choice": "complete"}], frozenset({"ask-user"}))
        self.assertEqual((m["agreement"], m["agreement_pre_brake"]), (0.5, 1.0))
        self.assertEqual((m["brake"]["overridden"], m["brake"]["agreement_pre_brake"], m["brake"]["agreement_post_brake"]),
                         (1, 1.0, 0.0))
        self.assertEqual(m["brake"]["by_rule"]["taint"]["cases"], 1)

    def test_last_n_limits_the_cases_and_a_silent_candidate_is_invalid(self):
        done = self.run_script("--last", "2")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout.strip().splitlines()[-1])["cases"], 2)
        FakeJev.status = 500
        failed = json.loads(self.run_script().stdout.strip().splitlines()[-1])
        self.assertEqual(failed["verdict"], "invalid")

    def test_the_settings_file_named_by_board_settings_configures_the_jev_arm(self):
        settings = self.root / "board-settings.json"
        settings.write_text(json.dumps({"decision_model": {"enabled": True, "backend": "jev", "consent": True,
                                                           "secret_ref": f"env://{KEY_ENV}", "base_url": self.url}}),
                            encoding="utf-8")
        done = subprocess.run([sys.executable, "-I", str(SCRIPT), "--data", str(self.data), "--arms", "logged,jev"],
                              capture_output=True, text=True, encoding="utf-8", timeout=120, cwd=str(self.root),
                              env={**os.environ, KEY_ENV: KEY, "BOARD_SETTINGS": str(settings)})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout.strip().splitlines()[-1])["jev_answered"], 6)

    def test_refuses_to_write_the_report_into_the_data_folder(self):
        before = digest(self.data)
        done = self.run_script("--out-json", str(self.data / "r.json"))
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(digest(self.data), before)

    def test_experiment_engine_runs_the_backtest_as_a_replay_arm(self):
        raw = spec.parse_yaml_or_json((HERE / "docs" / "experiments" / "DM-001-decision-models.yaml").read_text(encoding="utf-8"))
        self.assertEqual(spec.validate_spec(spec.spec_from_dict(raw)), [])
        raw["workload"] = {"replay": "scripts/backtest_decisions.py",
                           "args": ["--data", str(self.data), "--arms", "logged,jev", "--consent", "--no-settings",
                                    "--secret-ref", f"env://{KEY_ENV}", "--jev-base-url", self.url]}
        os.environ[KEY_ENV] = KEY
        self.addCleanup(os.environ.pop, KEY_ENV, None)
        res = runner.run_replay(spec.spec_from_dict(raw), repo_root=HERE, ledger_path=self.root / "ledger.jsonl")
        self.assertEqual(res.verdict, "inconclusive", res.reason)
        self.assertEqual(res.numbers["cases"], 6)
        self.assertEqual(res.numbers["jev_agreement"], round(4 / 6, 4))


if __name__ == "__main__":
    unittest.main()
