"""Wave 6A review decisions, rendered evidence and browser contract."""
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
DATA = Path(tempfile.mkdtemp(prefix="board-wave6a-"))
os.environ["BOARD_DATA"] = str(DATA)
sys.path.insert(0, str(ROOT))
for name in list(sys.modules):
    if name == "board" or name.startswith("board."):
        del sys.modules[name]
from board import config, reviewgate, reviews, runs, store, visual_review

assert config.DATA == DATA


@pytest.fixture
def thread(tmp_path):
    parent = {"id": "T1", "cwd": str(tmp_path), "repo": "org/test", "engine": "claude",
              "created": "2020-01-01T00:00:00Z", "run": "idle", "title": "test"}
    store.state.update(threads={"T1": parent}, reviewClaims={}, messages=[
        {"thread": "T1", "state": "answered", "answer": "tests passed", "id": "w1", "text": "Improve readability"}])
    return parent


def test_ui_paths():
    ui = {"static/board.js", "static/board.css", "static/index.html", "static/icon.svg", "app.tsx",
          "web/Nav.vue", "main.scss", "a.jsx", "ui/Page.svelte", "web/main.html"}
    ignored = {"board/main.py", "README.md", "server.js", "tests/app.css", "docs/demo.html",
               "src/__tests__/a.tsx", "web/foo.test.jsx", "tests/static/board.js"}
    assert visual_review.touches_ui(ui | ignored) == sorted(ui)
    assert visual_review.touches_ui([r"static\board.js", "static/board.js"]) == ["static/board.js"]


@pytest.mark.parametrize("file", ["static/board.css", "static/icon.svg", "board/foo.py", "docs/a.html", "tests/view.tsx"])
def test_small_change_gate(thread, tmp_path, file):
    path = tmp_path / file
    path.parent.mkdir()
    path.write_text("example\n" * 12, encoding="utf-8")
    gate = reviewgate.gate("T1", thread)
    assessment = gate["assessment"]
    assert assessment["green"] and (assessment["files"], assessment["lines"]) == (1, 12)
    if not file.startswith("static/"):
        assert not assessment["reviews"] and "review" not in gate
        return
    assert assessment["reviews"] == [("quality", "deep")]
    assert gate["review"] == "quality"
    with patch.object(runs, "start_run") as launch:
        child = reviews.spawn_review("T1", {"reviewLevel": "deep"}, "quality")
        assert store.state["threads"][child]["reviewSeen"]["uiFiles"] == [file]
        assert "Vision Critic" in reviews.review_prompt(child, {}, "quality")
        assert reviewgate.starts(thread) == 1
        launch.assert_called_once()
        reviews.deliver_review("T1", child, "quality", {"verdict": "ok", "answer_id": "a"}, "ok", False)
        assert "review" not in reviewgate.gate("T1", thread)


def test_local_evidence(thread, tmp_path):
    root = tmp_path / "uat-artifacts"
    (root / "videos").mkdir(parents=True)
    shot, video = root / "main.png", root / "videos/walk.webm"
    shot.touch()
    video.touch()
    (root / "videos/old.webm").touch()
    (tmp_path / "outside.png").touch()
    manifest = root / "manifest.json"
    manifest.write_text(json.dumps({"screenshots": [{"path": "main.png"}, {"path": "../outside.png"}],
                                    "videos": ["videos/walk.webm"]}), encoding="utf-8")
    seen = {"uiFiles": ["static/index.html"], "where": str(tmp_path)}
    store.state["threads"]["R"] = {"reviewOf": "T1", "reviewSeen": seen}
    prompt = reviews.review_prompt("R", {}, "quality")
    for item in (shot, video, manifest, "static/index.html", "Vision Critic", "APPROVE intentional", "overlaps", "Improve readability"):
        assert str(item) in prompt
    assert "outside.png" not in prompt and "old.webm" not in prompt and "gh run download" not in prompt


def test_missing_manifest_fallback(tmp_path):
    root = tmp_path / "captures"
    root.mkdir()
    (root / "a.png").touch()
    (root / "b.webm").touch()
    for partial in (False, True):
        if partial:
            (root / "manifest.json").write_text("{", encoding="utf-8")
        evidence = visual_review.discover_uat_artifacts(tmp_path, "captures")
        assert evidence["screenshots"] == [str(root / "a.png")]
        assert evidence["videos"] == [str(root / "b.webm")]


@pytest.mark.parametrize("kind,ui", [("quality", True), ("quality", False), ("security", True), ("architecture", True)])
def test_pr_prompt(thread, kind, ui):
    seen = {"pr": "42", "where": "PR #42", "uiFiles": ["static/board.css"] if ui else []}
    store.state["threads"]["R"] = {"reviewOf": "T1", "reviewSeen": seen}
    prompt = reviews.review_prompt("R", {}, kind)
    for part in ("Vision Critic", "gh pr view 42", "gh run list --workflow checks.yml --branch", "gh run download",
                 "-n board-uat", "BOARD_RECORD_UAT=1 BOARD_UAT_OUT=", "pytest tests/browser/test_ui_e2e.py",
                 "APPROVE intentional layout", "Minor visual polish"):
        assert (part in prompt) == (kind == "quality" and ui)


def test_removed_browser_thresholds():
    # Container overflow is a responsive contract for the Settings sheet, not a pixel layout threshold.
    source = (ROOT / "tests/browser/test_ui_e2e.py").read_text(encoding="utf-8")
    for obsolete in ("check_layout", "gridTemplateColumns", "<= 52", "<= 26", "<= 350_000", "<= 1_500_000",
                     "bounding_box", "getBoundingClientRect", "to_have_css", "elapsed < 250"):
        assert obsolete not in source
