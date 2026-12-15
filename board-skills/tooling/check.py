"""Run offline maintainer checks for the Board Skills marketplace package."""

from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    checks = (("tooling/validate_package.py", "."),)
    for arguments in checks:
        result = subprocess.run([sys.executable, *map(str, arguments)], cwd=ROOT, check=False)
        if result.returncode:
            return result.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
