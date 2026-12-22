"""CHANGELOG.md exists, starts from the last stable tag and stays fit for a public repository: no e-mail addresses,
no home-folder paths, no thread numbers."""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_the_changelog_names_its_base_and_its_sections():
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert text.startswith("# Changelog\n")
    assert re.search(r"`stable-\d{8}`", text)
    for heading in ("## Unreleased", "## Since stable-"):
        assert heading in text


def test_the_changelog_holds_no_personal_details():
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert not re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", text), "an e-mail address"
    assert not re.search(r"(?i)(/home/|/Users/|C:\\Users\\)", text), "a home-folder path"
    assert not re.search(r"\bT\d{2,5}\b", text), "a thread number"
