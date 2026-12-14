"""The layers of the board (docs/repository-structure.md): a module imports from its own layer or the ones below it, and a
module that imports one above it (at module level: an import inside a function is how a cycle is broken, and is not
counted) is a violation. The violations of today are listed in KNOWN_UPWARD; the list may only shrink, and a module that
is not in LAYER fails the test, so a new module has to choose its layer.

Layers, lowest first: core (state, settings, plain helpers) < authority and engines (may this step happen; how an agent
CLI is driven: they ask each other through one function, the command check) < orchestration (what happens to a thread over time: runs, the decisions after a run, reviews,
the timers) < surface (the page and the API).
Run:  python -I tests\\test_layers.py
"""
import ast
import importlib.util
import pathlib
import tempfile
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent.parent
BOARD = HERE / "board"
RANK = {"core": 0, "authority": 1, "engines": 1, "orchestration": 2, "surface": 3}
LAYER = {
    "core": "actors compat subscriptions fence shapes config store textrules ghcalls periods usage stats statscache tokenstats cleanup",
    "authority": "policy permissions grants useronly peers ownbranches drivers classifier",
    "engines": "agents steer",
    "orchestration": "runs orch intake limits holds waits startwhen ciwatch continuity selfupdate probes steps threads effective "
                     "status discard adopt cloud cloudmerge runsettings events orders decider decisions brakes summaries reviewgate reviews "
                     "rounds prompts buttons followups quiet clearcheck looking reader bulk batches told",
    "surface": "web payload pagefiles app relay statsview filelinks remote",
}
LAYER_OF = {m: layer for layer, names in LAYER.items() for m in names.split()}

# Importer -> imported pairs that go up today. The list may only shrink: fix one, delete its line.
KNOWN_UPWARD: set[str] = set()


def module_imports(path: pathlib.Path) -> set[str]:
    """The board modules a file imports at module level (not inside a function, not under TYPE_CHECKING)."""
    out: set[str] = set()
    tree = ast.parse(path.read_text(encoding="utf-8"))

    def walk(body):
        for node in body:
            if isinstance(node, ast.ImportFrom):
                package = ".".join(("board", *path.relative_to(BOARD).parts[:-1]))
                target = importlib.util.resolve_name("." * node.level + (node.module or ""), package) if node.level else node.module
                if target and (target == "board" or target.startswith("board.")):
                    parts = target.split(".")[1:]
                    if parts and parts[0] in RANK and parts[0] != "engines":
                        parts = parts[1:]
                    out.update([parts[0]] if parts else [a.name for a in node.names])
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    parts = alias.name.split(".")
                    if parts[0] == "board" and len(parts) > 1:
                        offset = 2 if parts[1] in RANK and parts[1] != "engines" else 1
                        if len(parts) > offset:
                            out.add(parts[offset])
            elif isinstance(node, (ast.If, ast.Try)):
                if isinstance(node, ast.If) and "TYPE_CHECKING" in ast.dump(node.test):
                    continue
                walk(node.body)
                walk(getattr(node, "orelse", []))
                for h in getattr(node, "handlers", []):
                    walk(h.body)
    walk(tree.body)
    return out


def module_sources() -> list[pathlib.Path]:
    paths = list(BOARD.glob("*.py"))
    for layer in RANK:
        paths.extend(p for p in (BOARD / layer).glob("*.py")
                     if layer != "engines" or LAYER_OF.get(p.stem) == "engines")
    return [p for p in paths if p.stem != "__init__"]


def modules() -> list[str]:
    return sorted({p.stem for p in module_sources()})


def upward() -> set[str]:
    found = set()
    for path in module_sources():
        m = path.stem
        for imp in module_imports(path):
            if imp in LAYER_OF and m in LAYER_OF and RANK[LAYER_OF[imp]] > RANK[LAYER_OF[m]]:
                found.add(f"{m} -> {imp}")
    return found


class Layers(unittest.TestCase):
    def test_legacy_and_packaged_sources_both_enforce_import_direction(self):
        for path in (BOARD / "textrules.py", BOARD / "core" / "textrules.py"):
            with self.subTest(path=path), mock.patch(__name__ + ".module_imports",
                                                   side_effect=lambda source, target=path: {"payload"} if source == target else set()):
                self.assertIn("textrules -> payload", upward())

    def test_every_module_has_a_layer(self):
        missing = [m for m in modules() if m not in LAYER_OF]
        self.assertEqual(missing, [], "a new module chooses its layer in tests/test_layers.py")
        self.assertEqual([m for m in LAYER_OF if m not in modules()], [], "a layer lists a module that is gone")

    def test_core_import_of_order_history_is_detected(self):
        with tempfile.TemporaryDirectory(prefix="board-layer-test-") as tmp:
            folder = pathlib.Path(tmp)
            (folder / "store.py").write_text("from . import told\n", encoding="utf-8")
            (folder / "told.py").write_text("from . import store\n", encoding="utf-8")
            with mock.patch(__name__ + ".BOARD", folder):
                self.assertEqual(upward(), {"store -> told"})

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
                if imp in LAYER_OF and f"{p.stem} -> {imp}" not in KNOWN_UPWARD:
                    self.assertLessEqual(RANK[LAYER_OF[imp]], RANK["engines"], f"{p.name} imports {imp}")


def module_imports_in_package(path: pathlib.Path) -> set[str]:
    """The board modules a driver imports at module level (from .. import x, from ..x import y)."""
    return module_imports(path)


if __name__ == "__main__":
    unittest.main()
