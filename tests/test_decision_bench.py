"""The reading benchmark (tests/decision_bench): its test set is sound and safe to publish, and its harness scores right.
  - every text has a label from its task's list, an English and a German version, and a unique id
  - the set holds no email address, key, thread id, account name or address of a person or a company system
  - the label words parse out of a model's reply, the first one wins, anything else is no label
  - the board's own regexes run over the set without a key, and the summary counts accuracy, errors and cost
Run:  python -I -m pytest tests/test_decision_bench.py
"""
import importlib.util
import json
import pathlib
import re
import unittest

HERE = pathlib.Path(__file__).resolve().parent / "decision_bench"
spec = importlib.util.spec_from_file_location("decision_bench_harness", HERE / "bench.py")
assert spec and spec.loader
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)
SET = bench.load_set()


class TestSet(unittest.TestCase):
    def test_every_text_is_labelled_and_in_both_languages(self):
        ids = [it["id"] for it in SET]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertGreaterEqual(len(SET), 100)
        for it in SET:
            self.assertIn(it["label"], bench.LABELS[it["task"]], it["id"])
            self.assertTrue(it["en"].strip() and it["de"].strip(), it["id"])
            self.assertNotEqual(it["en"], it["de"], it["id"])
        for task, labels in bench.LABELS.items():
            seen = {it["label"] for it in SET if it["task"] == task}
            self.assertEqual(seen, set(labels), task)

    def test_the_set_is_safe_for_a_public_repository(self):
        text = json.dumps(SET, ensure_ascii=False)
        self.assertIsNone(re.search(r"[\w.+-]+@(?!example\.com)[\w-]+(\.[\w-]+)+", text))
        self.assertIsNone(re.search(r"(?i)sk-[a-z0-9]{16,}|ghp_[a-z0-9]{20,}|bearer\s+[a-z0-9._-]{20,}", text))
        self.assertIsNone(re.search(r"\bT\d{1,4}\b", text))
        self.assertIsNone(re.search(r"(?i)cogit|dhosno|enterpriseai|agent-db|ai_org|\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", text))


class TestHarness(unittest.TestCase):
    def test_label_parsing(self):
        self.assertEqual(bench.parse_label("message", "go_ahead"), "go_ahead")
        self.assertEqual(bench.parse_label("message", "  Refusal.\n"), "refusal")
        self.assertEqual(bench.parse_label("order_step", "no, yes"), "no")        # the first label word wins
        self.assertEqual(bench.parse_label("report", "unfinished"), "")           # a word that only contains a label is none
        self.assertEqual(bench.parse_label("report", "needs_user"), "needs_user")
        self.assertEqual(bench.parse_label("report", ""), "")

    def test_prompt_names_every_label_and_quotes_the_text(self):
        for task, labels in bench.LABELS.items():
            p = bench.prompt_for(task, "Merge it.")
            self.assertIn('"""\nMerge it.\n"""', p)
            for lab in labels:
                self.assertIn(lab, p)

    def test_summary_counts(self):
        rows = [{"lang": "en", "task": "message", "label": "order", "pred": "order", "secs": 0.5, "tin": 1000, "tout": 10, "error": ""},
                {"lang": "de", "task": "message", "label": "refusal", "pred": "order", "secs": 1.5, "tin": 1000, "tout": 10, "error": ""},
                {"lang": "de", "task": "report", "label": "finished", "pred": "", "secs": 0.0, "tin": 0, "tout": 0, "error": "URLError: x"}]
        s = bench.summarise("openai:gpt-4.1-mini", rows)
        self.assertEqual((s["n"], s["errors"], s["no_label"]), (3, 1, 1))
        self.assertEqual(s["acc"], 33.3)
        self.assertEqual((s["acc_en"], s["acc_de"]), (100.0, 0.0))
        self.assertAlmostEqual(s["usd_per_1000"], (2 * (1000 * 0.40 + 10 * 1.60) / 1e6) / 3 * 1000, places=4)

    def test_the_regexes_run_over_the_set_without_a_key(self):
        rows = bench.regex_baseline(bench.expand(SET))
        self.assertEqual(len(rows), 2 * len(SET))
        self.assertFalse([r for r in rows if r["error"] or not r["pred"]])
        s = bench.summarise("regex", rows)
        self.assertGreater(s["acc"], 40)
        self.assertEqual(s["usd_per_1000"], 0)

    def test_a_provider_without_its_key_is_skipped_by_name(self):
        import unittest.mock as mock
        import os
        old = os.environ.pop("CLOUDFLARE_API_TOKEN", None)
        try:
            with mock.patch.object(bench, "secret", return_value=""), self.assertRaises(SystemExit) as cm:
                bench.run_model("cloudflare:@cf/meta/llama-3.1-8b-instruct", bench.expand(SET)[:1])
            self.assertIn("CLOUDFLARE_API_TOKEN", str(cm.exception))
        finally:
            if old is not None:
                os.environ["CLOUDFLARE_API_TOKEN"] = old

    def test_a_key_comes_from_the_environment_first(self):
        import os
        old = os.environ.get("BENCH_TEST_KEY")
        os.environ["BENCH_TEST_KEY"] = "from-env"
        try:
            self.assertEqual(bench.secret("BENCH_TEST_KEY"), "from-env")
        finally:
            if old is None:
                del os.environ["BENCH_TEST_KEY"]
        self.assertEqual(bench.secret("BENCH_TEST_KEY_NOT_SET_ANYWHERE"), "")

    def test_a_typed_answer_model_gets_one_choice_question_and_its_option_name_is_the_label(self):
        import unittest.mock as mock
        seen = {}

        def fake_post(url, headers, body, timeout=60):
            seen.update(url=url, auth=headers["Authorization"], body=body)
            return {"model": "jev-1.14.0", "answers": {"q": {"type": "choice", "choice": "refusal", "confidence": 0.9,
                                                              "probabilities": {"go_ahead": 0.02, "refusal": 0.95, "question": 0.01, "order": 0.02}}},
                    "usage": {"input_tokens": 180, "output_tokens": 0}}, 0.1

        with mock.patch.object(bench, "post", fake_post):
            label, _secs, tin, tout, note = bench.call_jev("https://x/v1/systemone", "k", "jev-1.14.0", "message", "Do not merge it.")
        self.assertEqual((label, tin, tout), ("refusal", 180, 0))
        self.assertIn("0.95", note)
        q = seen["body"]["questions"]["q"]
        self.assertEqual((seen["body"]["state"], seen["body"]["model"], q["type"]), ("Do not merge it.", "jev-1.14.0", "choice"))
        self.assertEqual(set(q["criteria"]), set(bench.LABELS["message"]))
        self.assertLessEqual(len(q["criteria"]), 255)
        self.assertEqual(seen["auth"], "Bearer k")
        self.assertEqual(bench.parse_label("message", label), "refusal")

    def test_every_task_has_a_description_for_each_label(self):
        for task, labels in bench.LABELS.items():
            self.assertEqual(set(bench.CRITERIA[task]), set(labels))


if __name__ == "__main__":
    unittest.main()
