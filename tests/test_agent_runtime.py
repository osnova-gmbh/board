"""Registry publication and Fatt control protocol through real subprocesses."""
import os
from pathlib import Path
import subprocess
import sys
import textwrap

from fixtures.continuity.stand_in import make_python_cli


def run_board(tmp_path, source, **env):
    subprocess.run([sys.executable, "-I", "-c", "import sys; sys.path.insert(0, '.')\n" + textwrap.dedent(source)],
                   cwd=Path(__file__).resolve().parents[1], check=True, timeout=45,
                   env=dict(os.environ, BOARD_DATA=str(tmp_path), BOARD_SETTINGS=str(tmp_path / "settings.json"), **env))


def test_builtin_registry_publishes_to_existing_consumers(tmp_path):
    run_board(tmp_path, """
        from concurrent.futures import ThreadPoolExecutor
        from dataclasses import replace
        from threading import Event
        from board import agents, engines, plugins, runsettings, store

        host = plugins.PluginRegistry()
        plugins.ensure_builtins_registered(host)
        plugins.ensure_builtins_registered(host)
        assert not host.is_loaded("agent_runtime")
        assert "board.plugins.builtin.agent_runtime_plugin" not in sys.modules
        plugin = host.get("agent_runtime")
        from board.plugins_builtin.agent_runtime_plugin import AgentRuntimePlugin
        assert isinstance(plugin, AgentRuntimePlugin)
        assert host.is_enabled("agent_runtime") and plugin.manifest.tier == "core"
        assert plugin.registry is engines.REGISTRY
        assert set(plugin.status(None)["engines"]) == {"claude", "codex", "antigravity", "pi", "fatt"}
        for name in plugin.registry.names(work=True):
            assert engines.get(name).caps == engines.caps_of(name)
        entered, release = Event(), Event()
        def load():
            entered.set()
            assert release.wait(5)
            return engines.get("fatt")
        def add(name):
            caps = replace(engines.caps_of("fatt"), name=name, sid_field=name + "_sid")
            plugin.registry.register(engines.Adapter(caps, load))
        add("extra")
        with ThreadPoolExecutor(2) as pool:
            future = pool.submit(engines.get, "extra")
            try:
                assert entered.wait(2)
                pool.submit(add, "next").result(timeout=2)
                assert "next" in agents.work_engines()
                assert "next" in runsettings.by_key("agents")["options"]
                assert "next" not in runsettings.by_key("vision_order")["options"]
                assert store.engine_of({"engine": "next"}) == "next"
                assert engines.sid_fields()["next"] == "next_sid"
                try:
                    add("extra")
                except ValueError:
                    pass
                else:
                    raise AssertionError("a second adapter replaced an existing engine")
            finally:
                release.set()
            assert future.result() is engines.get("fatt")
    """)


def test_fatt_prompt_and_resume_over_private_control_endpoint(tmp_path):
    cli = tmp_path / "session.py"
    cli.write_text(textwrap.dedent("""
        import json, pathlib, socket, sys
        args = sys.argv
        assert "private message" not in str(args) and "--auto-approve" not in args and "--headless" in args
        path = pathlib.Path(args[args.index("--control-sock") + 1])
        session = pathlib.Path(args[args.index("--session") + 1])
        assert session.exists() == ("--continue" in args)
        if sys.platform == "win32":
            server = socket.socket()
            server.bind(("127.0.0.1", 0))
            server.listen()
            path.write_text("127.0.0.1:" + str(server.getsockname()[1]))
        else:
            server = socket.socket(socket.AF_UNIX)
            server.bind(str(path))
            server.listen()
        with server, server.accept()[0] as conn:
            request = json.loads(conn.makefile("rb").readline())
            assert request["method"] == "prompt" and request["params"]["text"].endswith("private message")
            conn.sendall((json.dumps({"result": {"ok": True}}) + chr(10)).encode())
        answer = "resumed" if session.exists() else "started"
        session.touch()
        print(json.dumps({"final_text": answer, "usage": {"micro_usd": 1234}}))
    """), encoding="utf-8")
    run_board(tmp_path, """
        import json, subprocess
        from board import config, engines, runs
        from board.engines.base import RunContext
        from board.engines.events import read
        t = {"id": "T1", "engine": "fatt", "cwd": str(config.DATA), "model": "sample"}
        for expected in ("started", "resumed"):
            plan = engines.get("fatt").plan_run(RunContext("T1", t, {}, expected, "private message"))
            assert runs.launch_facts(plan.args)["engine"] == "fatt"
            out = subprocess.check_output(plan.args, input=plan.prompt, text=True, timeout=20)
            event = next(e for e in read(json.loads(out)) if e.kind == "turn_end")
            assert event.data["final"] == expected and event.data["cost"] == 0.001234
    """, BOARD_FATT=make_python_cli(tmp_path / "bin", cli, name="fatt"))
