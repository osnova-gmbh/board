"""Windows pipe encoding must preserve replies even when the host locale cannot encode their characters."""
import io
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from board.runners import antigravity_cloud_runner
from board.runners import codex_cloud_runner


class UnicodeReplies(unittest.TestCase):
    def test_isolated_runner_entrypoints_write_utf8_in_a_legacy_windows_locale(self):
        for module in (antigravity_cloud_runner, codex_cloud_runner):
            with self.subTest(module=module.__name__), tempfile.TemporaryDirectory() as tmp:
                config = pathlib.Path(tmp) / "run.json"
                config.write_text("{}", encoding="utf-8")
                buffer = io.BytesIO()
                stream = io.TextIOWrapper(buffer, encoding="cp1252")

                def run(cfg, module=module):
                    module.emit({"type": "result", "result": "café 雲 — Привіт"})
                    return 0

                try:
                    with mock.patch.object(sys, "stdout", stream), mock.patch.object(sys, "argv", ["runner", str(config)]), \
                            mock.patch.object(module, "run", side_effect=run):
                        self.assertEqual(module.main(), 0)
                        stream.flush()
                    event = json.loads(buffer.getvalue().decode("utf-8"))
                    self.assertEqual(event["result"], "café 雲 — Привіт")
                finally:
                    stream.close()


if __name__ == "__main__":
    unittest.main()
