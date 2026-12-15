"""Validate the Board Skills marketplace manifests, skills, resources, and evals.

Follows Foundation Skillplane's validate_package.py, validate_skill.py, and
eval_skills.py (--validate-only) offline contract with stdlib-only Python.
"""

from __future__ import annotations

from collections.abc import Mapping
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CATALOG_NAME = "board-skills"
PLUGIN_NAME = "board"
SOURCE = "./plugins/board"
AGENT_PLUGIN_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
MARKDOWN_LINK = re.compile(r"\]\(([^)\s]+)\)")
SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
REQUIRED_FIELDS = {"name", "description"}
DESC_MIN = 30
DESC_MAX = 1024
MAX_SKILL_LINES = 300
MIN_TRIGGERS = 3
MIN_DISTRACTORS = 2
TRIGGER_PATTERNS = (
    r"[Uu]se when",
    r"when the user",
    r"when asked to",
    r"when someone",
    r"[Uu]se for",
    r"[Uu]se if",
    r"[Uu]se to",
)
SKILL_REFERENCE = re.compile(
    r"\b(?:[Ff]ollow|[Uu]se|[Ii]nvoke|[Rr]e-run|[Rr]un|[Hh]and(?:\s+\S+){0,3}\s+to|"
    r"[Ff]rom|[Nn]ot|[Uu]nder|[Ff]ollows|[Aa]lso\s+asks\s+for|[Aa]sks?\s+for)"
    r"\s+`([a-z][a-z0-9]*(?:-[a-z0-9]+)+)`"
)


def load_json(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return data


def catalog_entry(root: Path, filename: str) -> tuple[dict, dict]:
    catalog = load_json(root / filename)
    plugins = catalog.get("plugins")
    if catalog.get("name") != CATALOG_NAME or not isinstance(plugins, list) or len(plugins) != 1:
        raise ValueError(f"{filename} must list one {CATALOG_NAME} plugin")
    return catalog, plugins[0]


def validate_manifests(root: Path) -> None:
    plugin = root / SOURCE
    portable = load_json(plugin / "plugin.json")
    claude = load_json(plugin / ".claude-plugin" / "plugin.json")
    _, claude_entry = catalog_entry(root, ".claude-plugin/marketplace.json")
    cursor, cursor_entry = catalog_entry(root, ".cursor-plugin/marketplace.json")
    _, codex = catalog_entry(root, ".agents/plugins/marketplace.json")
    keys = ("name", "version", "description")
    identity = tuple(portable[key] for key in keys)
    if (
        identity[0] != PLUGIN_NAME
        or not isinstance(identity[1], str)
        or not VERSION.fullmatch(identity[1])
        or not isinstance(identity[2], str)
        or not identity[2].strip()
        or portable.get("$schema") != AGENT_PLUGIN_SCHEMA
    ):
        raise ValueError("Portable plugin identity or $schema is invalid")
    for manifest in (claude, claude_entry, cursor_entry):
        if tuple(manifest[key] for key in keys) != identity:
            raise ValueError("Plugin names, descriptions and versions must agree")
    if any(entry.get("source") != SOURCE for entry in (claude_entry, cursor_entry)):
        raise ValueError("Marketplace entries must use the local board plugin")
    if (cursor.get("metadata") or {}).get("version") != identity[1]:
        raise ValueError("Cursor marketplace version differs from plugin version")
    if codex.get("name") != identity[0] or codex.get("source") != {"source": "local", "path": SOURCE}:
        raise ValueError("Codex marketplace must use the local board plugin")


def parse_frontmatter(text: str) -> dict[str, str] | None:
    match = re.match(r"^---\s*\n(.*?)\n---", text, re.DOTALL)
    if not match:
        return None
    fields: dict[str, str] = {}
    lines = match.group(1).splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        if ":" in line:
            key, _, value = line.partition(":")
            key = key.strip()
            value = value.strip()
            if value in {">", ">-", "|", "|-"}:
                chunks: list[str] = []
                index += 1
                while index < len(lines) and (not lines[index].strip() or lines[index][0].isspace()):
                    if lines[index].strip():
                        chunks.append(lines[index].strip())
                    index += 1
                separator = " " if value.startswith(">") else "\n"
                fields[key] = separator.join(chunks)
                continue
            fields[key] = value
        index += 1
    return fields


def parse_eval_lists(text: str) -> Mapping[str, object]:
    """Parse top-level triggers/distractors string lists without requiring PyYAML."""
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError:
        yaml = None
    if yaml is not None:
        loaded = yaml.safe_load(text)
        if not isinstance(loaded, dict):
            raise ValueError("evals.yaml must contain a mapping")
        return {k: loaded.get(k) for k in ("triggers", "distractors")}
    result: dict[str, list[str]] = {}
    current_key: str | None = None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not line[0].isspace():
            key_match = re.match(r"^(\w+):\s*$", stripped)
            current_key = key_match.group(1) if key_match else None
            if current_key in ("triggers", "distractors"):
                result[current_key] = []
            continue
        if current_key in ("triggers", "distractors") and stripped.startswith("- "):
            raw = stripped[2:].strip()
            if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
                raw = raw[1:-1]
            result[current_key].append(raw)
    return result


def validate_skills_and_resources(root: Path) -> int:
    skills_root = root / SOURCE / "skills"
    folders = sorted(path for path in skills_root.iterdir() if path.is_dir())
    if not folders:
        raise ValueError("Board package contains no skills")
    known_skills = {folder.name for folder in folders}
    errors: list[str] = []

    for folder in folders:
        skill_file = folder / "SKILL.md"
        if not skill_file.is_file():
            errors.append(f"{folder.name}: missing SKILL.md")
            continue
        nested = sorted(p for p in folder.rglob("SKILL.md") if p != skill_file and p.is_file())
        for extra in nested:
            errors.append(f"{folder.name}: nested {extra.relative_to(folder).as_posix()} is not allowed")

        text = skill_file.read_text(encoding="utf-8")
        if len(text.splitlines()) > MAX_SKILL_LINES:
            errors.append(f"{folder.name}: SKILL.md exceeds {MAX_SKILL_LINES} lines")
        for ref in sorted({m.group(1) for m in SKILL_REFERENCE.finditer(text)}):
            if ref not in known_skills:
                errors.append(f"{folder.name}: references unknown skill `{ref}`")

        fm = parse_frontmatter(text)
        if fm is None:
            errors.append(f"{folder.name}: SKILL.md has no YAML frontmatter")
            continue
        missing = REQUIRED_FIELDS - fm.keys()
        if missing:
            errors.append(f"{folder.name}: missing frontmatter fields: {', '.join(sorted(missing))}")
            continue
        name = fm["name"]
        desc = fm["description"]
        if name != folder.name or not SLUG.fullmatch(name) or len(name) > 64:
            errors.append(f"{folder.name}: invalid or mismatched name {name!r}")
        if not (DESC_MIN <= len(desc) <= DESC_MAX):
            errors.append(f"{folder.name}: description length {len(desc)} outside {DESC_MIN}-{DESC_MAX}")
        if not any(re.search(pattern, desc) for pattern in TRIGGER_PATTERNS):
            errors.append(f"{folder.name}: description has no Foundation trigger phrase")

        md_files = [skill_file, *sorted((folder / "references").glob("*.md"))]
        for md_file in md_files:
            for link in MARKDOWN_LINK.findall(md_file.read_text(encoding="utf-8")):
                target = link.split("#", 1)[0]
                if target and ":" not in target:
                    resolved = (md_file.parent / target).resolve()
                    if not resolved.is_relative_to(root.resolve()) or not resolved.exists():
                        errors.append(f"Missing packaged resource {target!r} in {md_file.relative_to(root)}")

        evals_file = folder / "evals.yaml"
        if not evals_file.is_file():
            errors.append(f"{folder.name}: missing evals.yaml")
            continue
        try:
            eval_data = parse_eval_lists(evals_file.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"{folder.name}: cannot parse evals.yaml: {exc}")
            continue
        for key, minimum in (("triggers", MIN_TRIGGERS), ("distractors", MIN_DISTRACTORS)):
            values = eval_data.get(key)
            if not isinstance(values, list) or len(values) < minimum:
                errors.append(f"{folder.name}: {key} must be a list of at least {minimum} strings")
            elif any(not isinstance(item, str) or not item.strip() for item in values):
                errors.append(f"{folder.name}: {key} must contain only non-empty strings")

    if errors:
        raise ValueError("\n  - ".join(["skill validation failed:", *errors]))
    return len(folders)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    root = Path(argv[0]).resolve() if argv else ROOT
    try:
        validate_manifests(root)
        count = validate_skills_and_resources(root)
    except (OSError, KeyError, TypeError, ValueError) as error:
        print(f"Board Skills package: {error}", file=sys.stderr)
        return 1
    print(f"Board Skills manifests agree and {count} skills, resources, and eval suites validated.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
