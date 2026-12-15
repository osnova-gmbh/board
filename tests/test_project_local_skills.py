"""Validate the project skill documents and actual folder discovery."""
import importlib.util
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / ".agents" / "skills"
EXPECTED = {"design-board", "recover-board", "audit-board", "plan-board-recovery",
            "execute-board-recovery", "verify-board-live"}
DOCUMENTS = sorted(SKILLS.glob("*/SKILL.md"))


def test_skill_inventory():
    assert {p.parent.name for p in DOCUMENTS} == EXPECTED
    assert set(SKILLS.rglob("SKILL.md")) == set(DOCUMENTS)


@pytest.mark.parametrize("document", DOCUMENTS, ids=lambda p: p.parent.name)
def test_skill_metadata_and_links(document):
    content = document.read_text(encoding="utf-8")
    sections = content.split("---\n", 2)
    assert sections[0] == "" and len(sections) == 3
    metadata = yaml.safe_load(sections[1])
    assert isinstance(metadata, dict)
    assert metadata["name"] == document.parent.name
    assert isinstance(metadata["description"], str) and metadata["description"].strip()
    assert len(metadata["description"]) <= 1024
    assert re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", metadata["name"])
    assert len(metadata["name"]) <= 64
    assert sections[2].strip()
    for target in re.findall(r"\[[^\]]+\]\(([^)]+)\)", sections[2]):
        if "://" not in target:
            assert (document.parent / target.split("#")[0]).is_file(), target
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert f"]({document.relative_to(ROOT).as_posix()})" in agents


def test_claude_delegates_to_agents():
    assert "](AGENTS.md)" in (ROOT / "CLAUDE.md").read_text(encoding="utf-8")


def test_board_discovers_project_skills(monkeypatch):
    spec = importlib.util.spec_from_file_location("project_board_skills", ROOT / "skills.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "ROOTS", [])
    monkeypatch.delenv("BOARD_SKILL_ROOTS", raising=False)
    found = {item["name"]: item for item in module._from_folders(ROOT)}
    assert set(found) == EXPECTED
    for document in DOCUMENTS:
        item = found[document.parent.name]
        assert Path(item["path"]).resolve() == document.resolve()
        assert item["description"]
