"""Experiment engine CLI: validate specs, run replay benchmarks, and render experiment summary."""
from __future__ import annotations

import argparse
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from board.experiments import fleet, runner, spec  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data", default=str(fleet.default_home("data")),
                    help="experiment ledger folder; must not be the production data/ or a board-data folder")
    ap.add_argument("--repo-root", default=str(ROOT))
    sub = ap.add_subparsers(dest="command", required=True)

    c = sub.add_parser("check", help="parse and validate an experiment spec file")
    c.add_argument("spec")

    r = sub.add_parser("replay", help="run a replay-mode experiment spec and write its uniform result")
    r.add_argument("spec")
    r.add_argument("--write-result", action="store_true", help="write result.yaml beside the spec")

    sm = sub.add_parser("summary", help="render markdown summary from data/experiments.jsonl")
    sm.add_argument("--out", default="")

    args = ap.parse_args(argv)
    repo_root = pathlib.Path(args.repo_root)

    try:
        data_dir = fleet.reject_production_data(pathlib.Path(args.data), repo_root)
        ledger = data_dir / "experiments.jsonl"
        if args.command == "check":
            spec_path = pathlib.Path(args.spec)
            loaded = spec.load_spec(spec_path)
            errs = spec.validate_spec(loaded)
            if errs:
                print(json.dumps({"ok": False, "id": loaded.id, "errors": errs}, indent=2))
                return 1
            print(json.dumps({"ok": True, "id": loaded.id, "mode": loaded.mode, "arms": list(loaded.arms)}, indent=2))
        elif args.command == "replay":
            spec_path = pathlib.Path(args.spec)
            loaded = spec.load_spec(spec_path)
            exp_dir = spec_path.parent if args.write_result else None
            res = runner.run_replay(loaded, repo_root=repo_root, ledger_path=ledger, exp_dir=exp_dir)
            print(json.dumps(res.to_dict(), indent=2))
            return 0 if res.verdict != "invalid" else 1
        elif args.command == "summary":
            md = runner.render_summary_md(ledger)
            if args.out:
                out_path = pathlib.Path(args.out)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(md, encoding="utf-8")
            else:
                print(md, end="")
    except (spec.SpecError, fleet.ExpFleetError, ValueError, OSError) as exc:
        print(f"experiment {args.command}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
