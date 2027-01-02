"""The dynamic Board CLI (board/plugins/cli.py, scripts/board_cli.py): subcommands generated from describe() specs,
lazy at every step (listing and help import no plugin), JSON output for the Supervisor, and real runs of plugin and
board operations against an isolated data folder through the real script.

Run:  uv run pytest tests/test_plugin_dynamic_cli.py -q
"""
from __future__ import annotations

import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = HERE / "scripts" / "board_cli.py"

from board.plugins import cli
from board.plugins.builtin.manifests import BUILTIN_SPECS


def run_cli(data: pathlib.Path, *args: str, code: str | None = None) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "BOARD_DATA": str(data), "BOARD_SETTINGS": str(data / "board-settings.json"),
           "BOARD_DOTENV": "0"}
    cmd = [sys.executable, "-I", str(SCRIPT), *args] if code is None else [sys.executable, "-c", code, *args]
    if code is not None:
        env["PYTHONPATH"] = str(HERE)
    return subprocess.run(cmd, cwd=str(HERE), env=env, capture_output=True, text=True, timeout=180)


class SpecParsing(unittest.TestCase):
    def test_a_spec_becomes_typed_subcommands(self) -> None:
        spec = cli.parse_spec({"name": "demo", "summary": "s", "operations": [
            {"name": "do_it", "summary": "go", "params": [
                {"name": "count", "type": "int", "required": True},
                {"name": "dry_run", "type": "bool", "default": True},
                {"name": "tags", "type": "list"},
                {"name": "extra", "type": "json", "default": {}},
                {"name": "mode", "type": "str", "choices": ["a", "b"]}]}]})
        provider = cli.Provider("demo", "s", dict, lambda op, a: a)
        provider._spec = spec
        parser = cli.build_provider_parser(provider)
        ns = parser.parse_args(["do-it", "--count", "3", "--no-dry-run", "--tags", "x", "y", "--extra", '{"k": 1}',
                                "--mode", "b"])
        self.assertEqual((ns.operation, ns.count, ns.dry_run, ns.tags, ns.extra, ns.mode),
                         ("do-it", 3, False, ["x", "y"], {"k": 1}, "b"))
        with self.assertRaises(SystemExit):
            parser.parse_args(["do-it"])                             # --count is required
        with self.assertRaises(SystemExit):
            parser.parse_args(["do-it", "--count", "1", "--mode", "c"])

    def test_malformed_specs_are_refused(self) -> None:
        for bad in ({}, {"name": "x", "operations": [{}]},
                    {"name": "x", "operations": [{"name": "a"}, {"name": "a"}]},
                    {"name": "x", "operations": [{"name": "a", "params": [{"name": "p", "type": "blob"}]}]},
                    {"name": "x", "operations": [{"name": "a", "params": [{"name": "json"}]}]}):
            with self.assertRaises(cli.SpecError):
                cli.parse_spec(bad)

    def test_round_trip_catalogue_is_json(self) -> None:
        spec = cli.parse_spec(cli.CORE_SPEC)
        d = cli.spec_to_dict(spec)
        self.assertEqual(json.loads(json.dumps(d))["name"], "board")
        self.assertIn("plugins", [o["name"] for o in d["operations"]])


class RealScript(unittest.TestCase):
    def setUp(self) -> None:
        self.data = pathlib.Path(tempfile.mkdtemp(prefix="board-dyn-cli-"))
        (self.data / "board-settings.json").write_text("{}", encoding="utf-8")

    def test_help_lists_every_provider_without_loading_any_plugin(self) -> None:
        probe = ("import io, json, sys, contextlib\n"
                 "from board.plugins import cli\n"
                 "buf = io.StringIO()\n"
                 "rc = cli.main(['--help'], out=buf)\n"
                 "rc2 = cli.main(['storage-manager', '--help'], out=io.StringIO())\n"
                 "from board.plugins.builtin.manifests import BUILTIN_SPECS\n"
                 "targets = {'board.plugins.' + t.split(':')[0] for _, t in BUILTIN_SPECS.values()}\n"
                 "mods = sorted(targets.intersection(sys.modules))\n"
                 "print(json.dumps({'rc': rc, 'help': buf.getvalue(), 'mods': mods}))")
        out = run_cli(self.data, code=probe)
        self.assertEqual(out.returncode, 0, out.stderr)
        res = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertEqual(res["rc"], 0)
        self.assertIn("stats", res["help"])
        for name in ("board", "api", *BUILTIN_SPECS):
            self.assertIn(name, res["help"])
        self.assertEqual(res["mods"], [], "help and a built-in's operation list come from static specs")

    def test_json_listing_enable_and_run_a_plugin_operation_end_to_end(self) -> None:
        out = run_cli(self.data, "--json", "board", "plugins")
        self.assertEqual(out.returncode, 0, out.stderr)
        listed = {p["id"]: p for p in json.loads(out.stdout)["plugins"]}
        self.assertIn("stats", listed)
        self.assertEqual(set(listed), set(BUILTIN_SPECS))
        self.assertFalse(any(p["loaded"] for p in listed.values()))

        runtime = run_cli(self.data, "--json", "agent_runtime", "status")
        self.assertEqual(runtime.returncode, 0, runtime.stderr)
        self.assertIn("fatt", json.loads(runtime.stdout)["status"]["engines"])

        out = run_cli(self.data, "--json", "storage-manager", "inventory")
        self.assertEqual(out.returncode, 1)
        self.assertEqual(json.loads(out.stdout), {"ok": False, "error": "plugin storage-manager is disabled"})

        out = run_cli(self.data, "board", "enable", "--id", "storage-manager", "--json")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(json.loads(out.stdout)["enabled"])
        settings = json.loads((self.data / "board-settings.json").read_text(encoding="utf-8"))
        self.assertTrue(settings["plugins"]["storage-manager"]["enabled"])

        out = run_cli(self.data, "storage-manager", "inventory", "--categories", "temp_dirs", "--json")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("categories", json.loads(out.stdout))

        out = run_cli(self.data, "storage-manager", "inventory", "--pressure", "boom")
        self.assertEqual(out.returncode, 2)                          # argparse refuses a value outside the choices
        self.assertIn("invalid choice", out.stderr)

    def test_routes_provider_calls_the_mounted_http_handlers(self) -> None:
        out = run_cli(self.data, "--json", "api", "get-plugins", "--query", "id=storage-manager")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)["plugin"]["id"], "storage-manager")
        out = run_cli(self.data, "--json", "api", "get-plugins", "--query", "id=ghost")
        self.assertEqual(out.returncode, 1)
        self.assertEqual(json.loads(out.stdout), {"ok": False, "error": "unknown plugin: ghost", "status": 404})

    def test_describe_is_the_full_machine_readable_catalogue(self) -> None:
        out = run_cli(self.data, "describe")
        self.assertEqual(out.returncode, 0, out.stderr)
        cat = {p["name"]: p for p in json.loads(out.stdout)["providers"]}
        self.assertIn("stats", cat)
        self.assertEqual(set(cat), {"board", "api", *BUILTIN_SPECS})
        self.assertTrue(all(o["readOnly"] for o in cat["orchestration"]["operations"]))   # a read-only boundary
        ops = {o["command"]: o for o in cat["storage-manager"]["operations"]}
        self.assertEqual(ops["housekeeping-run"]["params"][0]["flag"], "--job")
        self.assertTrue(ops["inventory"]["readOnly"])
        out = run_cli(self.data, "describe", "ghost")
        self.assertEqual(out.returncode, 1)

    def test_board_entry_point_delegates_ops(self) -> None:
        buf = io.StringIO()
        from board import cli as board_cli
        old = sys.stdout
        sys.stdout = buf
        try:
            rc = board_cli.main(["ops", "--help"])
        finally:
            sys.stdout = old
        self.assertEqual(rc, 0)
        self.assertIn("providers:", buf.getvalue())

    def test_unknown_provider_fails_cleanly(self) -> None:
        out = run_cli(self.data, "--json", "nope", "x")
        self.assertEqual(out.returncode, 1)
        self.assertIn("unknown provider", json.loads(out.stdout)["error"])


if __name__ == "__main__":
    unittest.main()
