import argparse
import ast
import sys
import re
import csv
import subprocess
import json
import hashlib
from pathlib import Path
from collections import Counter

PIN = "4d399242c9fa84ef244cbc2398fee03617738b35"

parser = argparse.ArgumentParser(
    description="Compare a verified T672 ledger against the current checkout; no completion classification is inferred."
)
parser.add_argument("--inputs", type=Path, required=True)
parser.add_argument("--output", type=Path, required=True)
args = parser.parse_args()
ROOT = Path.cwd()
sys.path.insert(0, str(ROOT))
from board import config  # noqa: E402 -- evaluate the assigned checkout only

INPUT = args.inputs
OUT = args.output
OUT.mkdir(parents=True, exist_ok=True)


def functions(source):
    tree = ast.parse(source)
    out = {}

    def scan(nodes, classes=()):
        for n in nodes:
            if isinstance(n, ast.ClassDef):
                scan(n.body, (*classes, n.name))
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test_"):
                out[(".".join(classes), n.name)] = ast.dump(n, include_attributes=False)

    scan(tree.body)
    return out


expected_hashes = {
    "functions-current.csv": "1d4b35fb76d962ea4fcc691ee9ce04197ee0fae83e0d36a643640472dfa7cb20",
    "files-current.csv": "1999ba526e7e59d76213cfbeb899f762ec2cde7aee97abdaae3c503c0f98a2f4",
    "REPORT.md": "8d4837723e7069d7ac4c5e27f0148ef2d5b0b91cad7b6f150f9bde9b15748d48",
    "PLAN-current.md": "1d91b727344a386e35f18f2f3e2cc85284eb5c8a30586416d20c4feb4f365e24",
}
for name, expected in expected_hashes.items():
    if hashlib.sha256((INPUT / name).read_bytes()).hexdigest() != expected:
        raise ValueError(f"{name} does not match the final pinned T672 artifact")

rows = list(csv.DictReader((INPUT / "functions-current.csv").open(newline="", encoding="utf-8")))
files = list(csv.DictReader((INPUT / "files-current.csv").open(newline="", encoding="utf-8")))
if len(rows) != 3336 or Counter(r["category"] for r in rows) != Counter(R=1292, E=37, F=2007) or len(files) != 170:
    raise ValueError("input ledger does not match the final pinned T672 census")
cache = {}
result = []
for row in rows:
    file = row["file"]
    path = ROOT / file
    if file not in cache:
        old = subprocess.check_output(["git", *config.GIT_SAFE, "show", PIN + ":" + file], text=True)
        current = path.read_text(encoding="utf-8") if path.exists() else None
        cache[file] = (functions(old), functions(current) if current else {}, current == old)
    old, new, identical = cache[file]
    key = (row["class"], row["function"])
    if key not in old:
        status = "generated_method_retain" if row["category"] != "F" else "source_mapping_required"
    elif key not in new:
        status = "removed_or_renamed_requires_replacement_mapping"
    elif old[key] == new[key]:
        status = "unchanged_module" if identical else "body_unchanged_fixture_review_required"
    else:
        status = "changed_body_behavior_review_required"
    result.append({k: row[k] for k in ("file", "class", "function", "line", "category")} | {"comparison": status})
with (OUT / "function-reconciliation.csv").open("w", newline="", encoding="utf-8") as f:
    w = csv.DictWriter(f, fieldnames=list(result[0]))
    w.writeheader()
    w.writerows(result)
summary = {
    "audit_revision": PIN,
    "comparison_basis": "working tree at captured HEAD; changed paths are included",
    "working_tree_tests": subprocess.check_output(
        ["git", *config.GIT_SAFE, "status", "--porcelain", "--", "tests"], text=True
    ).splitlines(),
    "branch_head": subprocess.check_output(["git", *config.GIT_SAFE, "rev-parse", "HEAD"], text=True).strip(),
    "main": subprocess.check_output(["git", *config.GIT_SAFE, "rev-parse", "origin/main"], text=True).strip(),
    "audit_modules": len(files),
    "audit_functions": len(rows),
    "flagged_comparison_counts": dict(Counter(r["comparison"] for r in result if r["category"] == "F")),
    "qualification": "Structural comparison is a work queue, not proof of replacement or safe deletion. Retired/renamed and fixture-changed scenarios still need explicit behavioral mapping. New tests/main additions are separate from the frozen audit.",
}
(OUT / "reconciliation-summary.json").write_text(json.dumps(summary, indent=2) + "\n")
priorities = dict(
    re.findall(r"^\| (tests/[^|]+?\.py) \| [REF] \| [^|]+ \| (P[012]|KEEP) \|", (INPUT / "PLAN-current.md").read_text(), re.M)
)
if len(priorities) != 170:
    raise ValueError("replacement plan does not map every audited module")
per_file = []
for file in files:
    matches = [r for r in result if r["file"] == file["file"]]
    per_file.append(
        {
            "file": file["file"],
            "audit_category": file["category"],
            "priority": priorities[file["file"]],
            "audit_F": int(file["F"]),
            "comparison": dict(Counter(r["comparison"] for r in matches if r["category"] == "F")),
        }
    )
summary["files"] = per_file
summary["verified_inputs"] = {
    name: hashlib.sha256((INPUT / name).read_bytes()).hexdigest()
    for name in ("functions-current.csv", "files-current.csv", "REPORT.md", "PLAN-current.md")
}
known = {r["file"] for r in files}
summary["added_test_modules_outside_frozen_inventory"] = [
    p
    for p in subprocess.check_output(["git", *config.GIT_SAFE, "ls-files", "tests"], text=True).splitlines()
    if Path(p).name.startswith("test_") and p.endswith(".py") and p not in known
]
(OUT / "reconciliation-summary.json").write_text(json.dumps(summary, indent=2) + "\n")
print(json.dumps({k: v for k, v in summary.items() if k not in ("files", "added_test_modules_outside_frozen_inventory")}, indent=2))
