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
    "core": "backend hostmem retries senders db skills thread_ids startwhen_models quiet fsguard cleanup stray_servers storage fence shapes config store textrules stops ghcalls periods pricing usage stats generations quality statscache statsview tokenstats measurements cycle scorecard statsimport cloudturns systemd vault fleet fleet_secrets fleet_autoscale fleet_lifecycle housekeeping memjobs diskjobs reset_schedule agy_vm_limit supervisor_handover compaction resources result_cards capabilities context_layer tags supervisor_playbook",
    "authority": "actor policy permissions grants useronly peers ownbranches drivers classifier mobile_auth federation_crypto federation_guard tailnet production keyhole taint",
    "engines": "agents steer session_attach",
    "orchestration": "dag_dispatch branchmerge cloudcensus cloudend assessments delivery local_worktree scratch adopt followups openwork cloudhelper cloudmerge cloudoverflow cloudobserve winverify pr_recovery pr_scope hotfixsweep pr_replacements pr_sweep mergequeue trunk_webhooks skills_check runs intake limits holds waits startwhen ciwatch claims continuity comeback quota parked selfupdate probes steps threads status discard cloud events orders brakes summaries visual_review prompts buttons batches watchdog federation_transport federation threadcontrol plugins metrics_feedback conv_links morning_report cogit_plugins decision_models",
    "surface": "server brief filelinks relay web payload pagefiles app runsettings federation_http cli cli_dynamic",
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


CORE = "core"    # the board/core/ package: `from .core import config` in board/, `from . import config` inside it
# The board modules that live in board/store/: the name callers use -> its file there.
STORE_FILES = {"store": "core.py", "db": "db.py", "threads": "threads.py", "orders": "orders.py", "senders": "senders.py",
               "thread_ids": "ids.py", "backend": "backend.py"}
STORE_NAMES = {file[:-3]: name for name, file in STORE_FILES.items()}   # ids -> thread_ids, core -> store


def board_names(node: ast.ImportFrom, level: int, package: str = "") -> set[str]:
    """The board modules one relative import names, for a file whose package is board at `level` dots (`package` is the
    board/ package the file sits in, "core" or "store", or ""). board.core's modules count by their own names
    (from .core import config, from .core.config import X: config); board/store/ files by the names callers use."""
    mod = node.module.split(".") if node.module else []
    if node.level == level:
        parts = mod[1:] if mod[:1] == [CORE] else mod
        if parts[:1] == ["store"]:
            if len(parts) > 1:                                              # from .store.db import x
                return {STORE_NAMES.get(parts[1], parts[1])}
            if node.names:                                                  # from .store import db
                return {STORE_NAMES.get(a.name, a.name) for a in node.names}
        return {parts[0]} if parts else {a.name for a in node.names}
    if node.level == level - 1 and level == 2:                              # a sibling in board/core/ or board/store/
        if package == "store":
            return {STORE_NAMES.get(mod[0], mod[0])} if mod else {STORE_NAMES.get(a.name, a.name) for a in node.names}
        return {mod[0]} if mod else {a.name for a in node.names}
    return set()


def module_imports(path: pathlib.Path) -> set[str]:
    """The board modules a file imports at module level (not inside a function, not under TYPE_CHECKING)."""
    out: set[str] = set()
    tree = ast.parse(path.read_text(encoding="utf-8"))
    package = path.parent.name if path.parent.parent == BOARD and path.parent.name in (CORE, "store") else ""
    level = 2 if package else 1                                               # board/core/x.py: `from .. import y` is board.y

    def walk(body):
        for node in body:
            if isinstance(node, ast.ImportFrom):
                out.update(board_names(node, level, package))               # from . import a, b / from .a import x
            elif isinstance(node, (ast.If, ast.Try)):
                if isinstance(node, ast.If) and "TYPE_CHECKING" in ast.dump(node.test):
                    continue
                walk(node.body)
                walk(getattr(node, "orelse", []))
                for h in getattr(node, "handlers", []):
                    walk(h.body)
    walk(tree.body)
    return out


# Packages that take a layer as one module: every file in them counts, and imports inside the package are its own.
LAYERED_PACKAGES = ("plugins",)


def modules() -> list[str]:
    flat = {p.stem for p in BOARD.glob("*.py")} | {p.stem for p in (BOARD / CORE).glob("*.py")}
    flat -= {"__init__"}
    moved = {name for name, file in STORE_FILES.items() if (BOARD / "store" / file).is_file()}
    return sorted(flat | moved | {name for name in LAYERED_PACKAGES if (BOARD / name / "__init__.py").is_file()})


def module_path(m: str) -> pathlib.Path:
    """A module's code: board/store/ or board/core/ when it moved there (board/<m>.py is then only its shim), else board/<m>.py."""
    for moved in (BOARD / "store" / STORE_FILES.get(m, "-"), BOARD / CORE / f"{m}.py"):
        if moved.is_file():
            return moved
    return BOARD / f"{m}.py"


source = module_path      # the name the persistence tests use


def package_imports(pkg: str) -> set[str]:
    """The board modules any file of board/<pkg>/ (at any depth) imports at module level, outside the package itself."""
    out: set[str] = set()
    root = BOARD / pkg
    for path in sorted(root.rglob("*.py")):
        parts = [pkg, *path.relative_to(root).parent.parts]          # the package the file lives in, below board/
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if not isinstance(node, ast.ImportFrom) or node.level == 0:
                continue
            base = parts[:len(parts) - (node.level - 1)]
            if node.level - 1 > len(parts):
                continue
            targets = [[*base, *node.module.split(".")]] if node.module else [[*base, a.name] for a in node.names]
            for t in targets:
                if t and t[0] != pkg:
                    out.add(t[0])
    return out


def imports_of(m: str) -> set[str]:
    return package_imports(m) if m in LAYERED_PACKAGES and (BOARD / m).is_dir() else module_imports(module_path(m))


def upward() -> set[str]:
    found = set()
    for m in modules():
        for imp in imports_of(m):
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

    def test_moved_core_modules_keep_their_old_names_as_the_same_module(self):
        import importlib
        import sys
        sys.path.insert(0, str(HERE))
        try:
            for p in sorted((BOARD / CORE).glob("*.py")):
                if p.stem in ("__init__", "server"):
                    continue
                shim = BOARD / f"{p.stem}.py"
                self.assertTrue(shim.is_file(), f"board/core/{p.name} keeps a shim board/{p.name}")
                self.assertIn(f'alias(__name__, "{p.stem}")', shim.read_text(encoding="utf-8"), f"board/{p.name} is only the alias shim")
                self.assertIs(importlib.import_module(f"board.{p.stem}"), importlib.import_module(f"board.core.{p.stem}"))
        finally:
            sys.path.remove(str(HERE))

    def test_repository_root_holds_only_one_line_launchers(self):
        for p in sorted(HERE.glob("*.py")):
            lines = [ln for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(lines), 1, f"{p.name}: code goes in board/, the root keeps one-line launchers only")
            self.assertIn("run_path", lines[0], f"{p.name} only launches a file in board/")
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

    def test_security_package_keeps_its_layers_and_its_shims(self):
        pkg = BOARD / "security"
        names = {p.stem for p in pkg.glob("*.py")} - {"__init__"}
        self.assertEqual(names, set(SECURITY_MODULES), "register new board/security modules in tests/test_layers.py")
        for name in SECURITY_MODULES:
            shim = (BOARD / f"{name}.py").read_text(encoding="utf-8")
            self.assertIn(f'importlib.import_module("board.security.{name}")', shim, f"board/{name}.py must stay a shim")
            self.assertIn("sys.modules[__name__].__class__ = _Alias", shim, f"board/{name}.py must delegate to the moved module")
            self.assertNotIn("\ndef ", shim, f"board/{name}.py must hold no code of its own")
            for imp in module_imports_in_package(pkg / f"{name}.py"):
                if imp in LAYER_OF and name in LAYER_OF:
                    self.assertLessEqual(RANK[LAYER_OF[imp]], RANK[LAYER_OF[name]],
                                         f"board/security/{name}.py imports the higher layer module {imp}")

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
        pkg = BOARD / "plugins" / "builtin"
        self.assertTrue(pkg.is_dir(), "missing board/plugins/builtin package")
        for imp in package_imports("plugins"):
            if imp in LAYER_OF:
                self.assertLessEqual(RANK[LAYER_OF[imp]], RANK["orchestration"],
                                     f"board/plugins/ must not import surface module {imp}")
        shim = BOARD / "plugins_builtin"
        self.assertTrue((shim / "__init__.py").is_file(), "keep the board/plugins_builtin compatibility shim")
        for p in sorted(shim.glob("*.py")):
            self.assertEqual(module_imports_in_package(p), set(), f"board/plugins_builtin/{p.name} is a shim only")

    def test_plugins_package_is_registered_and_lazy(self):
        pkg = BOARD / "plugins"
        expected = {"__init__", "cli", "cogit", "event_bus", "host", "registry", "routes"}
        self.assertEqual({p.stem for p in pkg.glob("*.py")}, expected, "register new board/plugins modules here")
        self.assertEqual({p.stem for p in (pkg / "builtin").glob("*.py")},
                         {"__init__", "agent_runtime_plugin", "experiments", "fleet", "fleet_plugin", "history", "manifests", "morning_report", "stats", "stats_plugin", "storage_manager"})
        self.assertEqual({p.stem for p in (pkg / "core/orchestration").glob("*.py")},
                         {"__init__", "plugin", "decisions", "engine", "multi_orch", "orch", "resolution", "reviewgate",
                          "reviews", "rounds", "supervisor"})
        # The package root imports nothing at runtime: every host name resolves on first use.
        self.assertEqual(module_imports(pkg / "__init__.py"), set())
        for light in ("event_bus", "routes"):
            self.assertEqual(module_imports_in_package(pkg / f"{light}.py"), set(),
                             f"board/plugins/{light}.py imports no board module at module level (cheap to import)")

    def test_package_imports_resolve_relative_levels(self):
        with tempfile.TemporaryDirectory(prefix="board-layer-test-") as tmp:
            folder = pathlib.Path(tmp)
            (folder / "plugins" / "builtin").mkdir(parents=True)
            (folder / "plugins" / "__init__.py").write_text("", encoding="utf-8")
            (folder / "plugins" / "host.py").write_text("from .. import store, config\nfrom . import registry\n",
                                                          encoding="utf-8")
            (folder / "plugins" / "builtin" / "x.py").write_text("from ... import web\nfrom ..host import A\n",
                                                                   encoding="utf-8")
            with mock.patch(__name__ + ".BOARD", folder):
                self.assertEqual(package_imports("plugins"), {"store", "config", "web"})

    def test_fleet_subsystem_loads_only_through_its_plugin(self):
        """Federation and fleet provisioning are one lazy plugin (board/plugins/builtin/fleet_plugin.py): no module
        outside them imports one at module level, and the plugin itself imports none of them at any level."""
        fleet = set(FLEET_MODULES)
        for m in modules():
            if m in fleet:
                continue
            self.assertEqual(imports_of(m) & fleet, set(),
                             f"{m} imports the fleet at module level: reach it through fleet_plugin, inside a function")
        for name in ("fleet_plugin.py", "fleet.py"):
            plugin = BOARD / "plugins" / "builtin" / name
            self.assertEqual(any_board_imports_in_package(plugin) & fleet, set(), name)
        # The light helpers import only config from the board (level 3 from board/plugins/builtin/): never the host.
        helpers = ast.parse((BOARD / "plugins" / "builtin" / "fleet_plugin.py").read_text(encoding="utf-8")).body
        self.assertEqual({(n.level, n.module, tuple(a.name for a in n.names)) for n in helpers
                          if isinstance(n, ast.ImportFrom) and n.level}, {(3, None, ("config",))})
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


SECURITY_MODULES = ("actor", "capabilities", "drivers", "keyhole", "mobile_auth", "peers", "relay", "tailnet")
FLEET_MODULES = ("federation", "federation_crypto", "federation_guard", "federation_http", "federation_transport",
                 "fleet", "fleet_autoscale", "fleet_lifecycle", "fleet_secrets")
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
