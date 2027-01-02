"""The layers of the board (docs/repository-structure.md): a module imports from its own layer or the ones below it, and a
module that imports one above it (at module level: an import inside a function is how a cycle is broken, and is not
counted) is a violation. The violations of today are listed in KNOWN_UPWARD; the list may only shrink, and a module that
is not in LAYER fails the test, so a new module has to choose its layer.

Layers, lowest first: core (state, settings, plain helpers) < authority and engines (may this step happen; how an agent
CLI is driven: they ask each other through one function, the command check) < orchestration (what happens to a thread over time: runs, the decisions after a run, reviews,
the timers) < surface (the page and the API).
The persistence package board/store/ counts as the modules it holds, under the names callers use: store (core.py, the
body of board.store), db, threads, orders, senders, thread_ids (ids.py) and backend. Their old flat files are shims that
import the real module, so a module's imports are read from its file in board/store/ (STORE_FILES).
Run:  python -I tests\\test_layers.py
"""
import ast
import pathlib
import tempfile
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent.parent
BOARD = HERE / "board"
RANK = {"core": 0, "authority": 1, "engines": 1, "orchestration": 2, "surface": 3}
LAYER = {
    "core": "backend hostmem retries senders db skills thread_ids startwhen_models quiet fsguard cleanup stray_servers storage fence shapes config store textrules stops ghcalls periods pricing usage stats generations quality statscache statsview tokenstats measurements cycle scorecard statsimport cloudturns systemd fleet fleet_secrets fleet_autoscale fleet_lifecycle housekeeping memjobs diskjobs reset_schedule agy_vm_limit supervisor_handover compaction resources result_cards capabilities context_layer tags super_playbook",
    "authority": "actor policy permissions grants useronly peers ownbranches drivers classifier mobile_auth federation_crypto federation_guard tailnet production keyhole taint",
    "engines": "agents steer session_attach",
    "orchestration": "dag_dispatch branchmerge cloudcensus cloudend assessments delivery local_worktree scratch adopt followups openwork cloudhelper cloudmerge cloudoverflow cloudobserve winverify pr_recovery pr_scope hotfixsweep pr_replacements pr_sweep mergequeue trunk_webhooks skills_check runs orch multi_orch super_agent intake limits holds waits startwhen ciwatch claims continuity comeback quota parked settle selfupdate probes steps threads status discard cloud events orders decider decisions brakes summaries reviewgate reviews visual_review rounds prompts buttons batches watchdog federation_transport federation threadcontrol plugins metrics_feedback conv_links morning_report cogit_plugins decision_models",
    "surface": "brief filelinks relay web payload pagefiles app runsettings federation_http cli",
}
LAYER_OF = {m: layer for layer, names in LAYER.items() for m in names.split()}

# Importer -> imported pairs that go up today. The list may only shrink: fix one, delete its line.
KNOWN_UPWARD: set[str] = {
    "agents -> prompts",
    "agents -> status",
    "cleanup -> peers",
    "permissions -> intake",
    "stats -> threads",
    "steer -> orders",
    "store -> orders",
    "store -> payload",
    "store -> peers",
}


# The board modules that live in board/store/: the name callers use -> its file there.
STORE_FILES = {"store": "core.py", "db": "db.py", "threads": "threads.py", "orders": "orders.py", "senders": "senders.py",
               "thread_ids": "ids.py", "backend": "backend.py"}
STORE_NAMES = {file[:-3]: name for name, file in STORE_FILES.items()}   # ids -> thread_ids, core -> store


def module_imports(path: pathlib.Path) -> set[str]:
    """The board modules a file imports at module level (not inside a function, not under TYPE_CHECKING)."""
    out: set[str] = set()
    tree = ast.parse(path.read_text(encoding="utf-8"))
    in_store = path.parent.name == "store" and path.parent.parent == BOARD
    root = 2 if in_store else 1                                             # the level of `from board ...`

    def named(level: int, first: str, names: list[str]) -> set[str]:
        if in_store and level == 1:                                         # a sibling in board/store/
            return {STORE_NAMES.get(first, first)} if first else {STORE_NAMES.get(n, n) for n in names}
        if first == "store" and names:                                      # from .store import db / from .store.db import x
            return {STORE_NAMES.get(n, n) for n in names}
        return {first} if first else set(names)

    def walk(body):
        for node in body:
            if isinstance(node, ast.ImportFrom) and node.level in (1, root):
                parts = (node.module or "").split(".")
                if node.module is None:                                     # from . import a, b
                    out.update(named(node.level, "", [a.name for a in node.names]))
                elif parts[0] == "store" and len(parts) > 1 and node.level == root:
                    out.add(STORE_NAMES.get(parts[1], parts[1]))            # from .store.db import x
                else:                                                       # from .a import x  (a package: its first part)
                    out.update(named(node.level, parts[0], [a.name for a in node.names] if len(parts) == 1 else []))
            elif isinstance(node, (ast.If, ast.Try)):
                if isinstance(node, ast.If) and "TYPE_CHECKING" in ast.dump(node.test):
                    continue
                walk(node.body)
                walk(getattr(node, "orelse", []))
                for h in getattr(node, "handlers", []):
                    walk(h.body)
    walk(tree.body)
    return out


def modules() -> list[str]:
    flat = {p.stem for p in BOARD.glob("*.py") if p.stem != "__init__"}
    return sorted(flat | {name for name, file in STORE_FILES.items() if (BOARD / "store" / file).is_file()})


def source(m: str) -> pathlib.Path:
    """The file that holds module m's code: its file in board/store/ when it lives there (board/<m>.py is then a shim)."""
    moved = BOARD / "store" / STORE_FILES.get(m, "-")
    return moved if moved.is_file() else BOARD / f"{m}.py"


def upward() -> set[str]:
    found = set()
    for m in modules():
        for imp in module_imports(source(m)):
            if imp != m and imp in LAYER_OF and m in LAYER_OF and RANK[LAYER_OF[imp]] > RANK[LAYER_OF[m]]:
                found.add(f"{m} -> {imp}")
    return found


class Layers(unittest.TestCase):
    def test_every_module_has_a_layer(self):
        missing = [m for m in modules() if m not in LAYER_OF]
        self.assertEqual(missing, [], "a new module chooses its layer in tests/test_layers.py")
        self.assertEqual([m for m in LAYER_OF if m not in modules()], [], "a layer lists a module that is gone")

    def test_core_import_of_order_history_is_detected(self):
        with tempfile.TemporaryDirectory(prefix="board-layer-test-") as tmp:
            folder = pathlib.Path(tmp)
            (folder / "store.py").write_text("from . import orders\n", encoding="utf-8")
            (folder / "orders.py").write_text("from . import store\n", encoding="utf-8")
            with mock.patch(__name__ + ".BOARD", folder):
                self.assertEqual(upward(), {"store -> orders"})

    def test_the_persistence_modules_live_in_board_store_behind_thin_shims(self):
        store = BOARD / "store"
        self.assertFalse((BOARD / "store.py").exists(), "board.store is the package board/store/ (its body: core.py)")
        for name, file in STORE_FILES.items():
            self.assertTrue((store / file).is_file(), f"board/store/{file} ({name})")
            shim = BOARD / f"{name}.py"
            if name in ("store", "backend"):
                continue                                    # new names: no flat file, board.store / board.store.backend
            text = shim.read_text(encoding="utf-8")
            self.assertIn(f"from .store import {file[:-3]} as _module", text, shim.name)
            self.assertIn("sys.modules[__name__] = _module", text, f"{shim.name} must be the real module, not a copy")
            self.assertLess(len(text.splitlines()), 25, f"{shim.name} is a shim: the code lives in board/store/{file}")

    def test_imports_are_read_from_the_moved_files(self):
        self.assertIn("orders", module_imports(source("store")))          # core.py: from . import orders
        self.assertIn("config", module_imports(source("store")))          # core.py: from .. import config
        self.assertIn("thread_ids", module_imports(source("db")))         # db.py: from . import ids as thread_ids
        self.assertIn("agents", module_imports(source("threads")))        # threads.py: from .. import agents
        self.assertEqual(module_imports(BOARD / "db.py"), {"db"})         # the shim: only the module it stands for

    def test_no_new_import_goes_up(self):
        new = sorted(upward() - KNOWN_UPWARD)
        self.assertEqual(new, [], "a module imports one of a higher layer at module level: import inside the function that needs "
                                  "it, or move the shared part down (docs/repository-structure.md)")

    def test_the_list_of_known_ones_only_shrinks(self):
        gone = sorted(KNOWN_UPWARD - upward())
        self.assertEqual(gone, [], "fixed: delete these lines from KNOWN_UPWARD")

    def test_engines_do_not_import_the_layers_above_them(self):
        for p in sorted((BOARD / "engines").glob("*.py")):
            for imp in module_imports_in_package(p):
                if imp in LAYER_OF:
                    self.assertLessEqual(RANK[LAYER_OF[imp]], RANK["engines"], f"{p.name} imports {imp}")

    def test_pure_engine_modules_import_nothing_outside_engines(self):
        for name in PURE_ENGINE_MODULES:
            path = BOARD / "engines" / f"{name}.py"
            self.assertTrue(path.is_file(), f"missing pure engine module {name}.py")
            self.assertEqual(any_board_imports_in_package(path), set(),
                             f"board/engines/{name}.py must stay pure and import nothing from board outside board/engines/")

    def test_builtin_plugins_do_not_import_surface_layer(self):
        pkg = BOARD / "plugins_builtin"
        self.assertTrue(pkg.is_dir(), "missing board/plugins_builtin package")
        for p in sorted(pkg.glob("*.py")):
            for imp in module_imports_in_package(p):
                if imp in LAYER_OF:
                    self.assertLessEqual(
                        RANK[LAYER_OF[imp]],
                        RANK["orchestration"],
                        f"board/plugins_builtin/{p.name} must not import surface module {imp}",
                    )

    def test_fleet_subsystem_loads_only_through_its_plugin(self):
        """Federation and fleet provisioning are one lazy plugin (board/plugins_builtin/fleet_plugin.py): no module
        outside them imports one at module level, and the plugin itself imports none of them at any level."""
        fleet = set(FLEET_MODULES)
        for m in modules():
            if m in fleet:
                continue
            self.assertEqual(module_imports(source(m)) & fleet, set(),
                             f"{m} imports the fleet at module level: reach it through fleet_plugin, inside a function")
        plugin = BOARD / "plugins_builtin" / "fleet_plugin.py"
        self.assertEqual(any_board_imports_in_package(plugin) & fleet, set())
        self.assertEqual(module_imports_in_package(plugin), {"config", "plugins"})
        for p in sorted((BOARD / "experiments").glob("*.py")):
            self.assertEqual(any_board_imports_in_package(p) & (fleet | {"plugins_builtin"}), set(), p.name)

    def test_experiments_package_stays_below_orchestration_and_surface(self):
        pkg = BOARD / "experiments"
        self.assertTrue(pkg.is_dir(), "missing board/experiments package")
        expected = {"__init__", "adapters", "budget", "fleet", "preflight", "runner", "spec"}
        actual = {p.stem for p in pkg.glob("*.py")}
        self.assertEqual(actual, expected, "register new board/experiments modules in tests/test_layers.py")
        for p in sorted(pkg.glob("*.py")):
            for imp in module_imports_in_package(p):
                if imp in LAYER_OF:
                    self.assertLessEqual(
                        RANK[LAYER_OF[imp]],
                        RANK["engines"],
                        f"board/experiments/{p.name} must not import higher-layer module {imp}",
                    )


FLEET_MODULES = ("federation", "federation_crypto", "federation_http", "federation_transport", "fleet", "fleet_autoscale",
                 "fleet_lifecycle")
PURE_ENGINE_MODULES = ("caps", "cloudreceipts", "codex_paths", "events", "gate", "git", "handover", "host", "limits", "pricing", "quota",
                       "text", "usage", "wording")


def module_imports_in_package(path: pathlib.Path) -> set[str]:
    """The board modules a driver imports at module level (from .. import x, from ..x import y)."""
    out: set[str] = set()
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.ImportFrom) and node.level == 2:
            if node.module is None:
                out.update(a.name for a in node.names)
            else:
                out.add(node.module.split(".")[0])
    return out


def any_board_imports_in_package(path: pathlib.Path) -> set[str]:
    """Every import of a board module outside board/engines/ anywhere in a file (module level or inside functions)."""
    out: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom):
            if node.level >= 2:
                if node.module is None:
                    out.update(a.name for a in node.names)
                else:
                    out.add(node.module.split(".")[0])
            elif node.level == 0 and node.module and (node.module == "board" or node.module.startswith("board.")):
                if not node.module.startswith("board.engines"):
                    out.add(node.module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if (alias.name == "board" or alias.name.startswith("board.")) and not alias.name.startswith("board.engines"):
                    out.add(alias.name)
    return out


if __name__ == "__main__":
    unittest.main()
