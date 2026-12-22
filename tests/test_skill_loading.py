"""Skills load the way core-skillplane lays them out, and every engine is told to read the ones a message links."""
import importlib.util
import pathlib

spec = importlib.util.spec_from_file_location("board_skills", pathlib.Path(__file__).resolve().parent.parent / "board" / "skills.py")
skills = importlib.util.module_from_spec(spec)
spec.loader.exec_module(skills)


def make(root, rel, name, desc):
    d = root / rel / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {desc}\n---\nbody\n", encoding="utf-8")


def test_plugin_layout_is_discovered(tmp_path):
    make(tmp_path, "plugins/core/skills", "start-agent", "Begin work")
    make(tmp_path, ".claude/skills", "local-one", "Local")
    found = {s["name"] for s in skills.list_skills(None, tmp_path)}
    assert {"start-agent", "local-one"} <= found


def test_link_text_and_refs(tmp_path):
    make(tmp_path, "plugins/core/skills", "review-work", "Review")
    found = skills.list_skills(None, tmp_path)
    refs = skills.find_refs("please /review-work and core:review-work", found)
    assert [r["name"] for r in refs] == ["review-work"]
    assert "review-work" in skills.link_text(refs) and skills.link_text([]) == ""


if __name__ == "__main__":
    import tempfile
    import unittest

    class StandaloneSkills(unittest.TestCase):
        def test_layout(self):
            with tempfile.TemporaryDirectory() as folder:
                test_plugin_layout_is_discovered(pathlib.Path(folder))

        def test_references(self):
            with tempfile.TemporaryDirectory() as folder:
                test_link_text_and_refs(pathlib.Path(folder))

    unittest.main()
