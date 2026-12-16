"""Reject invalid UTF-8 and common signs of double-encoded text."""
from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = HERE.parents[1]
BROKEN = ("â€", "Â·", "Ã©", "�")


def main():
    failed = False
    for folder in ("static", "board", "prompts", "scripts"):
        for path in sorted((ROOT / folder).rglob("*")):
            if not path.is_file() or path == HERE or "__pycache__" in path.parts or path.suffix in (".ico", ".ttf"):
                continue
            try:
                content = path.read_text(encoding="utf-8")
            except UnicodeDecodeError as error:
                print(f"{path.relative_to(ROOT)}: {error}")
                failed = True
                continue
            for number, line in enumerate(content.splitlines(), 1):
                if any(marker in line for marker in BROKEN):
                    print(f"{path.relative_to(ROOT)}:{number}: possible mojibake")
                    failed = True
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
