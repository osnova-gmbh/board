"""The lazy dynamic ``board`` CLI (board/cli_dynamic.py): its contract, its laziness and its latency.

Offline tests run the real entry point in a fresh interpreter; live tests run it against the production HTTP handler
(tests/http_board.py) with a relay key, so every command is answered by the real Board.
"""
import argparse
import json
import os
import statistics
import subprocess
import sys
import threading
import time
import unittest

from http_board import HTTPBoard, ROOT

LAUNCH = ("import sys; sys.path.insert(0, " + repr(str(ROOT)) + "); from board.cli_dynamic import main; sys.exit(main())")
GROUPS = ("threads", "boards", "stats", "plugins", "processes")
HEAVY = ("board.plugins", "board.web", "board.store", "board.config", "board.app", "board.cogit_plugins",
         "urllib.request", "http.client", "hashlib", "hmac", "threading", "pathlib", "dataclasses")
CLEAN_ENV = {k: v for k, v in os.environ.items() if not k.startswith("BOARD_")}


def run(*args, env=None, stdin=None, timeout=30):
    proc = subprocess.run([sys.executable, "-B", "-I", "-c", LAUNCH, *args], env=env or CLEAN_ENV, input=stdin,
                          capture_output=True, text=True, encoding="utf-8", timeout=timeout)
    return proc.returncode, proc.stdout, proc.stderr


class Laziness(unittest.TestCase):
    def test_help_imports_no_board_module_and_no_http_stack(self):
        code = ("import sys,json; sys.path.insert(0, sys.argv[1]); from board import cli_dynamic\n"
                "try: cli_dynamic.main(sys.argv[2:])\nexcept SystemExit: pass\n"
                "print(json.dumps(sorted(m for m in sys.modules if m.startswith('board') or m in sys.argv[0:0] + "
                f"{list(HEAVY)!r})))")
        for argv in (["--help"], ["threads", "--help"], ["plugins", "--help"], ["stats", "period", "--help"]):
            proc = subprocess.run([sys.executable, "-B", "-I", "-c", code, str(ROOT), *argv], env=CLEAN_ENV,
                                  capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            loaded = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertEqual([m for m in loaded if m != "board" and m != "board.cli_dynamic"], [], argv)

    def test_only_the_named_group_is_built(self):
        from board import cli_dynamic
        cli_dynamic._cache.clear()
        cli_dynamic.commands("stats")
        self.assertEqual(set(cli_dynamic._cache), {"stats"})

    def test_help_is_fast(self):
        run("--help")                                             # warm the file cache
        times = []
        for _ in range(7):
            started = time.perf_counter()
            code, _, _ = run("threads", "--help")
            times.append(time.perf_counter() - started)
            self.assertEqual(code, 0)
        code = ("import sys,time; t=time.perf_counter(); sys.path.insert(0, sys.argv[1]); "
                "from board import cli_dynamic\n"
                "try: cli_dynamic.main(['--help'])\nexcept SystemExit: pass\n"
                "sys.stderr.write(str(time.perf_counter()-t))")
        inner = []
        for _ in range(7):
            proc = subprocess.run([sys.executable, "-B", "-I", "-c", code, str(ROOT)], env=CLEAN_ENV,
                                  capture_output=True, text=True, timeout=30)
            inner.append(float(proc.stderr.strip().splitlines()[-1]))
        self.assertLess(statistics.median(inner), 0.05, f"import + --help took {inner}")
        self.assertLess(statistics.median(times), 0.5, f"whole process (interpreter start included): {times}")


class Contract(unittest.TestCase):
    def test_every_group_lists_its_commands(self):
        for group in GROUPS:
            code, out, err = run(group, "--help")
            self.assertEqual(code, 0, err)
            self.assertIn("COMMAND", out)

    def test_unknown_group_and_missing_arguments_exit_two(self):
        self.assertEqual(run("nonsense")[0], 2)
        self.assertEqual(run("threads", "send", "T1")[0], 2)
        self.assertEqual(run("--via", "Bad Name", "threads", "list")[0], 2)

    def test_group_without_a_command_prints_help_and_exits_two(self):
        code, out, _ = run("threads")
        self.assertEqual(code, 2)
        self.assertIn("COMMAND", out)

    def test_board_not_running_exits_one_with_a_message_and_no_secret(self):
        env = {**CLEAN_ENV, "BOARD_RELAY_DRIVER_KEY": "s3cr3t-driver-key"}
        code, out, err = run("--port", "1", "--timeout", "2", "stats", "health", env=env)
        self.assertEqual(code, 1)
        self.assertNotIn("s3cr3t-driver-key", out + err)
        self.assertIn("does not answer", err)

    def test_missing_relay_key_is_reported(self):
        code, _, err = run("--data", str(ROOT / "no-such-data-folder"), "stats", "health")
        self.assertEqual(code, 1)
        self.assertIn("no relay key", err)

    def test_descriptors_cover_every_wire_route_of_the_readme_groups(self):
        from board import cli_dynamic
        paths = {c.path for g in GROUPS for c in cli_dynamic.commands(g)}
        for wanted in ("/api/threads", "/api/send", "/api/orchestrators", "/api/stats/period", "/api/plugins",
                       "/api/plugins/action", "/api/stray-servers/stop", "/api/stop"):
            self.assertIn(wanted, paths)

    def build(self, group, name, *argv):
        from board import cli_dynamic
        cmd = next(c for c in cli_dynamic.commands(group) if c.name == name)
        p = argparse.ArgumentParser()
        cli_dynamic.add_args(p, cmd)
        return cli_dynamic.build_request(cmd, p.parse_args(list(argv)))

    def test_requests_are_built_from_descriptors(self):
        self.assertEqual(self.build("threads", "list", "--tab", "need"), ("GET", "/api/threads?tab=need", {}))
        self.assertEqual(self.build("threads", "show", "T5"), ("GET", "/api/threads?thread=T5", {}))
        self.assertEqual(self.build("stats", "period", "--days", "7"), ("GET", "/api/stats/period?days=7", {}))
        m, path, body = self.build("threads", "send", "T5", "hello", "--stop-order", "--why", "x")
        self.assertEqual((m, path, body), ("POST", "/api/send", {"thread": "T5", "text": "hello", "by": "you",
                                                                   "stop_order": True, "why": "x"}))
        self.assertEqual(self.build("threads", "tags", "T5", "--action", "add", "--tags", "a, b")[2],
                         {"thread": "T5", "action": "add", "tags": ["a", "b"]})
        self.assertEqual(self.build("boards", "retire", "orch-2")[1], "/api/orchestrators/orch-2/retire")
        self.assertEqual(self.build("plugins", "disable", "storage-manager")[2],
                         {"id": "storage-manager", "enabled": False})

    def test_path_arguments_are_validated(self):
        from board import cli_dynamic
        with self.assertRaises(cli_dynamic.UsageError):
            self.build("boards", "retire", "../../api/stop")

    def test_plugin_actions_become_commands_with_parameters(self):
        from board import cli_dynamic
        described = {"card": {"actions": [{"action": "cleanup", "label": "Dry-run cleanup", "params": {"dry_run": True}},
                                          {"action": "bad name"}, "junk", {"action": "sample"}]}}
        cmds = cli_dynamic.plugin_commands("storage-manager", described)
        self.assertEqual([c.name for c in cmds], ["cleanup", "sample"])
        p = argparse.ArgumentParser()
        cli_dynamic.add_args(p, cmds[0])
        _, path, body = cli_dynamic.build_request(cmds[0], p.parse_args(["--param", "dry_run=false",
                                                                          "--param", "pressure=high"]))
        self.assertEqual((path, body), ("/api/plugins/action", {"id": "storage-manager", "action": "cleanup",
                                                                 "params": {"dry_run": False, "pressure": "high"}}))

    def test_plugin_params_default_from_the_card_and_json_merges(self):
        from board import cli_dynamic
        cmd = cli_dynamic.plugin_commands("p", {"card": {"actions": [{"action": "a", "params": {"x": 1}}]}})[0]
        p = argparse.ArgumentParser()
        cli_dynamic.add_args(p, cmd)
        self.assertEqual(cli_dynamic.build_request(cmd, p.parse_args([]))[2]["params"], {"x": 1})
        self.assertEqual(cli_dynamic.build_request(cmd, p.parse_args(["--json", '{"y": 2}']))[2]["params"], {"x": 1, "y": 2})

    def test_text_and_json_can_come_from_standard_input(self):
        from board import cli_dynamic
        cmd = next(c for c in cli_dynamic.commands("threads") if c.name == "send")
        p = argparse.ArgumentParser()
        cli_dynamic.add_args(p, cmd)
        ns = p.parse_args(["T5", "-"])
        old = sys.stdin
        try:
            sys.stdin = type("S", (), {"buffer": __import__("io").BytesIO("grüße\n".encode())})()
            self.assertEqual(cli_dynamic.build_request(cmd, ns)[2]["text"], "grüße")
        finally:
            sys.stdin = old

    def test_descriptor_cache_is_thread_safe(self):
        from board import cli_dynamic
        cli_dynamic._cache.clear()
        seen, errors = [], []

        def worker():
            try:
                seen.append(id(cli_dynamic.commands("plugins")))
            except Exception as exc:                                 # pragma: no cover
                errors.append(exc)
        threads = [threading.Thread(target=worker) for _ in range(16)]
        [t.start() for t in threads]
        [t.join(10) for t in threads]
        self.assertEqual(errors, [])
        self.assertEqual(len(set(seen)), 1)

    def test_board_entry_point_delegates_without_loading_the_server(self):
        code = ("import sys; sys.path.insert(0, sys.argv[1]); from board import cli\n"
                "try: cli.main(['threads', '--help'])\nexcept SystemExit: pass\n"
                "print('board.app' in sys.modules or 'board.web' in sys.modules)")
        proc = subprocess.run([sys.executable, "-B", "-I", "-c", code, str(ROOT)], env=CLEAN_ENV, capture_output=True,
                              text=True, timeout=30)
        self.assertEqual(proc.stdout.strip().splitlines()[-1], "False", proc.stderr)
        self.assertIn("COMMAND", proc.stdout)


class Transport(unittest.TestCase):
    """The signed request goes to one loopback address: no proxy, no redirect, a bounded answer, clear errors."""

    def serve(self, handler_body):
        import http.server

        hits = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append((self.path, self.headers.get("X-Board-Relay")))
                handler_body(self)

            def log_message(self, *args):
                pass
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1], hits

    def target(self, port):
        import pathlib
        from board import cli_dynamic
        return cli_dynamic.Target(port=port, data=pathlib.Path("unused"), via="test-cli", timeout=5.0)

    def setUp(self):
        from unittest import mock
        self.enterContext(mock.patch.dict(os.environ, {"BOARD_RELAY_DRIVER_KEY": "test-driver-key"}))

    def test_a_redirect_is_not_followed_and_the_signature_goes_nowhere_else(self):
        from board import cli_dynamic
        other_port, other_hits = self.serve(lambda h: (h.send_response(200), h.end_headers(), h.wfile.write(b"{}")))

        def redirect(h):
            h.send_response(302)
            h.send_header("Location", f"http://127.0.0.1:{other_port}/stolen")
            h.end_headers()
        port, hits = self.serve(redirect)
        status, _ = cli_dynamic.send(self.target(port), "GET", "/api/health", {})
        self.assertEqual(status, 302)
        self.assertEqual(len(hits), 1)
        self.assertEqual(other_hits, [])

    def test_proxy_variables_never_see_a_loopback_call(self):
        from unittest import mock
        from board import cli_dynamic
        proxy_port, proxy_hits = self.serve(lambda h: (h.send_response(200), h.end_headers(), h.wfile.write(b"{}")))
        port, hits = self.serve(lambda h: (h.send_response(200), h.end_headers(), h.wfile.write(b'{"ok": true}')))
        with mock.patch.dict(os.environ, {"HTTP_PROXY": f"http://127.0.0.1:{proxy_port}",
                                          "http_proxy": f"http://127.0.0.1:{proxy_port}"}):
            status, text = cli_dynamic.send(self.target(port), "GET", "/api/health", {})
        self.assertEqual((status, json.loads(text)), (200, {"ok": True}))
        self.assertEqual(proxy_hits, [])
        self.assertEqual(len(hits), 1)
        self.assertTrue(hits[0][1].startswith("v1.test-cli."))
        self.assertNotIn("test-driver-key", hits[0][1])

    def test_an_oversized_answer_is_refused(self):
        from unittest import mock
        from board import cli_dynamic
        port, _ = self.serve(lambda h: (h.send_response(200), h.end_headers(), h.wfile.write(b"x" * 5000)))
        with mock.patch.object(cli_dynamic, "MAX_RESPONSE_BYTES", 1000):
            status, text = cli_dynamic.send(self.target(port), "GET", "/api/health", {})
        self.assertEqual(status, 0)
        self.assertIn("refused", text)

    def test_a_cut_off_answer_is_an_error_not_a_traceback(self):
        from board import cli_dynamic

        def cut(h):
            h.send_response(200)
            h.send_header("Content-Length", "100")
            h.end_headers()
            h.wfile.write(b"short")
        port, _ = self.serve(cut)
        status, text = cli_dynamic.send(self.target(port), "GET", "/api/health", {})
        self.assertEqual(status, 0)
        self.assertIn("does not answer", text)


class Validation(unittest.TestCase):
    def build(self, group, name, *argv):
        from board import cli_dynamic
        cmd = next(c for c in cli_dynamic.commands(group) if c.name == name)
        p = argparse.ArgumentParser()
        cli_dynamic.add_args(p, cmd)
        return cli_dynamic.build_request(cmd, p.parse_args(list(argv)))

    def test_a_zero_is_a_value_not_an_absent_option(self):
        self.assertEqual(self.build("stats", "period", "--days", "0")[1], "/api/stats/period?days=0")
        self.assertEqual(self.build("plugins", "events", "--limit", "0")[1], "/api/plugins/events?limit=0")

    def test_a_bad_port_or_timeout_exits_two_with_a_message(self):
        for args, env in ((("--port", "70000", "stats", "health"), {}), (("--timeout", "0", "stats", "health"), {}),
                          (("--timeout", "nan", "stats", "health"), {}), (("stats", "health"), {"BOARD_PORT": "abc"})):
            code, _, err = run(*args, env={**CLEAN_ENV, **env})
            self.assertEqual(code, 2, args)
            self.assertTrue(err.strip(), args)

    def test_unicode_answers_survive_an_ascii_console(self):
        import http.server
        port_holder = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = json.dumps({"title": "Grüße \u2192 日本"}, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port_holder.append(server.server_address[1])
        env = {**CLEAN_ENV, "BOARD_RELAY_DRIVER_KEY": "k", "PYTHONIOENCODING": "ascii"}
        proc = subprocess.run([sys.executable, "-B", "-I", "-c", LAUNCH, "--port", str(port_holder[0]), "stats", "health"],
                              env=env, capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout.decode("utf-8"))["title"], "Grüße \u2192 日本")


class Live(HTTPBoard):
    def setUp(self):
        super().setUp()
        self.assertTrue(self.evaluate('from board import relay; relay.key(); print(json.dumps(relay.key_file().is_file()))'))

    def cli(self, *args, stdin=None):
        return run("--port", str(self.port), "--data", str(self.data), *args, env=self.env, stdin=stdin, timeout=45)

    def test_threads_list_and_show_read_the_real_board(self):
        code, out, err = self.cli("threads", "list", "--tab", "all")
        self.assertEqual(code, 0, err)
        self.assertIn("T5", json.dumps(json.loads(out)))
        code, out, err = self.cli("--compact", "threads", "show", "T5")
        self.assertEqual(code, 0, err)
        self.assertNotIn("\n  ", out)
        code, _, err = self.cli("threads", "show", "T404")
        self.assertEqual(code, 1)
        self.assertIn("HTTP 404", err)

    def test_thread_write_is_signed_and_persisted(self):
        code, out, err = self.cli("threads", "tags", "T5", "--action", "set", "--tags", "alpha,beta")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["tags"], ["alpha", "beta"])
        self.assertEqual(self.snapshot()["threads"]["T5"]["tags"], ["alpha", "beta"])
        code, out, err = self.cli("threads", "status", "T5", "done")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.snapshot()["threads"]["T5"]["status"], "done")

    def test_boards_stats_processes_and_plugins_answer_json(self):
        for argv in (("boards", "list"), ("stats", "health"), ("stats", "baselines"), ("processes", "stray"),
                     ("processes", "running"), ("plugins", "list")):
            code, out, err = self.cli(*argv)
            self.assertEqual(code, 0, f"{argv}: {err}")
            json.loads(out)

    def test_plugin_actions_are_discovered_from_describe(self):
        code, out, err = self.cli("plugins", "show", "storage-manager")
        self.assertEqual(code, 0, err)
        actions = {a["action"] for a in json.loads(out)["plugin"]["card"]["actions"]}
        self.assertTrue({"sample", "inventory", "cleanup"} <= actions)
        code, out, err = self.cli("plugins", "storage-manager", "--help")
        self.assertEqual(code, 0, err)
        for name in actions:
            self.assertIn(name, out)
        code, _, err = self.cli("plugins", "no-such-plugin", "sample")
        self.assertEqual(code, 1)

    def test_plugin_writes_the_relay_may_not_make_are_refused_by_the_board(self):
        for argv in (("plugins", "storage-manager", "sample"), ("plugins", "enable", "storage-manager"),
                     ("plugins", "reload")):
            code, _, err = self.cli(*argv)
            self.assertEqual(code, 1, argv)
            self.assertIn("HTTP 403", err)

    def test_a_driver_key_alone_is_enough(self):
        key = subprocess.run([sys.executable, "-B", "-I", str(ROOT / "scripts" / "relay.py"), "--data", str(self.data),
                              "driver-key", "other-cli"], env=self.env, capture_output=True, text=True, timeout=30)
        own = key.stdout.strip()
        self.assertEqual(key.returncode, 0, key.stderr)
        env = {**self.env, "BOARD_RELAY_DRIVER_KEY": own}
        code, out, err = run("--port", str(self.port), "--data", str(self.data / "elsewhere"), "--via", "other-cli",
                             "stats", "health", env=env)
        self.assertEqual(code, 0, err)
        json.loads(out)

    def test_parallel_calls_do_not_block_each_other(self):
        results = []

        def call():
            results.append(self.cli("threads", "list")[0])
        threads = [threading.Thread(target=call) for _ in range(6)]
        started = time.perf_counter()
        [t.start() for t in threads]
        [t.join(60) for t in threads]
        self.assertEqual(results, [0] * 6)
        self.assertLess(time.perf_counter() - started, 40)


if __name__ == "__main__":
    unittest.main()
