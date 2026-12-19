"""Wave 2A security regressions on a disposable board."""
import ctypes
import json
import os
import socket
import stat
import subprocess
import sys
import unittest
from ctypes import wintypes
from fnmatch import fnmatchcase
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_real_http_lifecycle import BoardCase


class Wave2A(BoardCase):
    def test_windows_job_limits_before_resume(self):
        from board import peers
        api = Mock()
        api.CreateJobObjectW.return_value = 17
        seen = []
        api.SetInformationJobObject.side_effect = lambda job, kind, info, size: seen.append(info._obj.Basic.LimitFlags) or 1
        api.NtResumeProcess.side_effect = lambda handle: seen.append("resume") or 0
        with patch.object(sys, "platform", "win32"), patch.object(ctypes, "WinDLL", create=True, return_value=api):
            peers.contain(Mock(_handle=22), "T")
        self.assertEqual(seen, [0x2000, "resume"])
        self.assertEqual(peers._jobs[17], "T")

    def test_windows_tcp_table(self):
        from board import peers
        loop = 0x0100007F
        rows = [(2, loop, loop), (5, 0, loop), (5, loop, 0), (5, loop, loop)]
        values = [len(rows)]
        for pid, (state, local, remote) in enumerate(rows, 1):
            values.extend([state, local, socket.htons(1234), remote, socket.htons(7820), pid])
        table = (wintypes.DWORD * len(values))(*values)

        def get(buf, size, *_):
            size._obj.value = ctypes.sizeof(table)
            if len(buf) < ctypes.sizeof(table):
                return 122
            ctypes.memmove(buf, table, ctypes.sizeof(table))
            return 0

        api = Mock(GetExtendedTcpTable=get)
        with patch.object(sys, "platform", "win32"), patch.object(ctypes, "WinDLL", create=True, return_value=api):
            self.assertEqual(peers._win_tcp_owner(1234, 7820), 4)
            self.assertIsNone(peers._win_tcp_owner(1234, 7821))

    def test_linux_tcp_table(self):
        from board import peers
        loop = "0100007F"
        for local, remote, state, want in [(loop, loop, "01", 42), ("00000000", loop, "01", None),
                                           (loop, "00000000", "01", None), (loop, loop, "06", None)]:
            row = f"header\n0: {local}:04D2 {remote}:1E8C {state} - - - - - 99"
            with patch.object(Path, "read_text", return_value=row), patch.object(Path, "iterdir", side_effect=[
                    [Path("/proc/42")], [Path("/proc/42/fd/7")]]), patch.object(os, "readlink", return_value="socket:[99]"):
                self.assertEqual(peers._linux_tcp_owner(1234, 7820), want)

    def test_edit_denials(self):
        from board import agents, config
        deny = agents.edit_rules()["deny"]
        self.assertIn("Edit(//**/.git/config)", deny)
        self.assertIn("Edit(//**/.git/hooks/**)", deny)
        rules = json.loads(agents.pi_gate("T", "r")["BOARD_PI_GATE"])["rules"]
        for base, suffix in [(config.DATA, "/**"), (config.HERE, "/.git/config"), (config.HERE, "/.git/hooks/**")]:
            path = base.resolve().as_posix()
            if os.name == "nt":
                path = path[0].lower() + path[1:]
            spec = "/" + path[0] + path[2:] if os.name == "nt" else path
            self.assertIn(f"Edit(/{spec}{suffix})", deny)
            self.assertIn(path + suffix, rules["deny_edit"])
        for name in ("state.pending.json", "state.tmp", "own-branches/T", "runtime/session-x"):
            self.assertTrue(any(fnmatchcase((self.data.resolve() / name).as_posix().lower(), p.lower()) for p in rules["deny_edit"]))

    def test_git_options_and_commit(self):
        from board import cloud, config, continuity, reviewgate
        for option in ("core.sshCommand=false", "credential.helper="):
            self.assertEqual(config.GIT_SAFE[config.GIT_SAFE.index(option) - 1], "-c")
        cwd = str(self.data)
        with patch.object(subprocess, "run") as run, patch.object(continuity.ownbranches, "of", return_value=["feature"]):
            run.side_effect = [subprocess.CompletedProcess([], 0, output) for output in
                               ("ok", "ok", "feature", "M  file", "", "", "abcdef")]
            reviewgate._git(cwd, "diff", "HEAD")
            cloud._git(cwd, "status")
            self.assertEqual(continuity.wip_commit("T", {"cwd": cwd}, "timeout"), "abcdef")
        prefix = ["git", *config.GIT_SAFE, "-C", cwd]
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(len(commands), 7)
        for args in commands:
            self.assertEqual(args[:len(prefix)], prefix)
        self.assertIn("--no-ext-diff", commands[0])
        self.assertIn("--no-textconv", commands[0])
        self.assertIn("--no-verify", commands[-2])

    def test_corrupt_state_and_valid_backup(self):
        from board import config
        for content in ("null", "[]", '{"threads":[]}', "{"):
            config.STATE_FILE.write_text(content, encoding="utf-8")
            self.assertEqual(self.store.load(), dict(threads={}, messages=[], permissions=[], alwaysAllowed={}))
        self.store.pending_file().write_text('{"threads":{"T":{}}}', encoding="utf-8")
        self.assertIn("T", self.store.load()["threads"])

    def test_network_paths(self):
        for cwd in ("//server/share", r"\/server/share", "local-link"):
            t = dict(cwd=cwd, driver="board")
            with patch.object(os.path, "realpath", return_value=r"\\server\share") as resolve:
                self.store.check_settings(t)
                if cwd != "local-link":
                    resolve.assert_not_called()
            self.assertEqual(t["driver"], "")

    def test_global_permissions(self):
        from board import grants
        dangerous = {"change-credentials", "skip-checks", "production", "delete-data", "rewrite-history",
                     "machine-setup", "real-people", "spend-big"}
        self.assertTrue(dangerous <= grants.NO_ALWAYS)
        self.store.state["alwaysAllowed"] = {"classes": {key: {} for key in dangerous}}
        self.assertEqual(grants.everywhere()["classes"], {})
        self.store.save_and_push()
        self.assertEqual(self.store.load()["alwaysAllowed"]["classes"], {})
        grants.card_always({"id": "T"}, [*dangerous, "merge-pr"], "run", every_thread=True)
        self.assertEqual(set(self.store.state["alwaysAllowed"]["classes"]), {"merge-pr"})

    def test_restart_handoff(self):
        from board import config, runs
        with patch.object(subprocess, "Popen") as start, patch.object(os, "_exit"), patch.dict(os.environ, BOARD_SESSION="legacy"):
            runs.restart_board()
        env = start.call_args.kwargs["env"]
        self.assertNotIn("BOARD_SESSION", env)
        self.assertNotIn(config.SESSION, env.values())
        path = Path(env["BOARD_SESSION_FILE"])
        self.assertEqual(path.parent, self.data / "runtime")
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        with patch.dict(os.environ, env, BOARD_SESSION="legacy"):
            self.assertEqual(config.read_session_env(), config.SESSION)
            self.assertFalse(path.exists())
            self.assertNotIn("BOARD_SESSION_FILE", os.environ)
            self.assertNotIn("BOARD_SESSION", os.environ)
            os.environ["BOARD_SESSION"] = "legacy"
            self.assertEqual(config.read_session_env(), "legacy")

    def test_untrusted_handoff_does_not_use_legacy_secret(self):
        from board import config, runs
        with patch.dict(os.environ, BOARD_SESSION_FILE="//host/share/session", BOARD_SESSION="legacy"):
            with patch.object(os.path, "realpath") as resolve:
                self.assertEqual(config.read_session_env(), "")
                resolve.assert_not_called()
        self.assertNotIn("BOARD_SESSION_FILE", runs.agent_env(BOARD_SESSION_FILE="ignored"))
        if os.name != "nt":
            path = self.data / "secret"
            path.write_text("test", encoding="utf-8")
            path.chmod(0o644)
            with patch.dict(os.environ, BOARD_SESSION_FILE=str(path), BOARD_SESSION="legacy"):
                self.assertEqual(config.read_session_env(), "")

    def test_failed_restart_cleans_up(self):
        from board import runs
        with patch.object(subprocess, "Popen", side_effect=OSError), self.assertRaises(OSError):
            runs.restart_board()
        self.assertFalse(list((self.data / "runtime").glob("session-*")))

    def test_cloud_event_url(self):
        from board import runs

        class EndOfEvents(Exception):
            pass

        def events(url):
            yield json.dumps({"type": "board.cloud", "url": url, "session": "sid"})
            raise EndOfEvents

        for url in ("https://example.org", "javascript:alert(1)", "data:text/html,x", "http://example.org", [], None):
            with patch.object(runs, "tail", return_value=events(url)), patch.object(runs.usage, "seen"), self.assertRaises(EndOfEvents):
                runs._read_run("T", {}, 1, "T-run.log", runs.RunActivity(), Mock())
            t = self.store.state["threads"]["T"]
            self.assertEqual(t["cloudSid"], "sid")
            self.assertEqual(t["cloudUrl"], url if url == "https://example.org" else "")

    def test_board_messages(self):
        from board import cloudmerge, grants, runs, threads
        self.store.state["threads"]["T"]["status"] = "working"
        with patch.object(threads, "enqueue") as enqueue, patch.object(cloudmerge, "request", return_value={"ok": False, "reason": "held"}):
            runs.auto_continue("T", "2", 1)
            cloudmerge._work("T", [("org/project", 7, "abc")])
        self.assertEqual(enqueue.call_count, 2)
        for call in enqueue.call_args_list:
            self.assertIs(call.kwargs["auto"], True)
            self.assertIs(call.kwargs["by_orch"], True)
            self.assertFalse(grants._mine(call.kwargs))

    def test_review_tools(self):
        from board import agents, engines
        with patch.object(agents, "owner_access"), patch.object(agents, "find_codex", return_value="codex"):
            for rt, parent in [({"mode": "plan"}, {}), ({}, {"kind": "probe"})]:
                args = engines.get("codex").review_args(rt, dict(parent, cwd=str(self.data)), "", "high", "-")
                self.assertEqual(args[args.index("-s") + 1], "read-only")
        args = engines.get("claude").review_args("opus", "high", "review-rules.md")
        denied = args[args.index("--disallowedTools") + 1].split(",")
        self.assertTrue({"Edit", "MultiEdit", "Write", "NotebookEdit", "SendMessage", "ListAgents"} <= set(denied))


if __name__ == "__main__":
    unittest.main()
