"""Experiment fleet CLI (throwaway ports 7900-7999 locally, 7840-7849 reserved on VPSs).

Distinct from scripts/fleet.py, which manages remote VPS server machines in board.db.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from board.experiments import fleet as exp_fleet  # noqa: E402
from board.experiments import spec as exp_spec  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--fleet-home", default=str(exp_fleet.default_home("fleet")),
                    help="registry and per-board state; must not be inside production data/ or a board-data folder")
    ap.add_argument("--repo-root", default=str(ROOT))
    sub = ap.add_subparsers(dest="command", required=True)

    u = sub.add_parser("up", help="start isolated fleet boards for an experiment spec")
    u.add_argument("spec")
    u.add_argument("--copies", type=int, default=1)
    u.add_argument("--real-engine", action="store_true", help="disable fixture_agent default")
    u.add_argument("--real-gh", action="store_true", help="disable fake_gh default")
    u.add_argument("--worktree", action="store_true", help="checkout detached worktree at base_sha per arm")
    u.add_argument("--port-start", type=int, default=exp_fleet.DEFAULT_PORT_START)
    u.add_argument("--port-end", type=int, default=exp_fleet.DEFAULT_PORT_END)

    st = sub.add_parser("status", help="list registered experiment fleet boards")
    st.add_argument("--exp", default="")
    st.add_argument("--json", action="store_true")

    se = sub.add_parser("send", help="POST JSON payload to a fleet board loopback HTTP API")
    se.add_argument("board")
    se.add_argument("path")
    se.add_argument("payload", help="JSON object string")

    co = sub.add_parser("collect", help="copy arm ledgers and fake_gh logs into one directory")
    co.add_argument("exp")
    co.add_argument("--dest", required=True)

    dn = sub.add_parser("down", help="stop boards recorded in fleet.json and remove worktrees")
    dn.add_argument("exp", nargs="?", default="")
    dn.add_argument("--keep-worktrees", action="store_true")

    vp = sub.add_parser("vps-plan", help="print VPS port-partitioned launch plan (7840-7849)")
    vp.add_argument("spec")
    vp.add_argument("--target", default="board-2")

    args = ap.parse_args(argv)
    repo_root = pathlib.Path(args.repo_root)

    try:
        fleet_home = exp_fleet.reject_production_data(pathlib.Path(args.fleet_home), repo_root)
        if args.command == "up":
            loaded = exp_spec.load_spec(pathlib.Path(args.spec))
            errs = exp_spec.validate_spec(loaded)
            if errs:
                print("\n".join(f"spec error: {e}" for e in errs), file=sys.stderr)
                return 1
            if args.copies < 1:
                print(f"exp_fleet up: copies must be >= 1 (got {args.copies})", file=sys.stderr)
                return 1
            if args.real_engine and float(loaded.budget.get("usd", 0.0)) <= 0.0:
                print("spec error: --real-engine is forbidden when budget usd cap is 0 (fixture-only)", file=sys.stderr)
                return 1
            wanted = len(loaded.arms) * args.copies
            cap = int(loaded.budget["boards"])
            if wanted > cap:
                print(f"spec error: {wanted} boards ({len(loaded.arms)} arms x {args.copies} copies) exceeds "
                      f"budget boards cap {cap}", file=sys.stderr)
                return 1
            launched = exp_fleet.up(
                exp_id=loaded.id,
                arms=loaded.arms,
                fleet_home=fleet_home,
                repo_root=repo_root,
                base_sha=loaded.base_sha,
                copies=args.copies,
                use_fixture=not args.real_engine,
                use_fake_gh=not args.real_gh,
                use_worktree=args.worktree,
                port_start=args.port_start,
                port_end=args.port_end,
            )
            print(json.dumps(launched, indent=2))
        elif args.command == "status":
            rows = exp_fleet.status(fleet_home, exp_id=args.exp)
            if args.json:
                print(json.dumps(rows, indent=2))
            else:
                for r in rows:
                    print(f"{r['name']:<24} port={r['port']} pid={r['pid']} alive={r['alive']} arm={r['arm']}")
        elif args.command == "send":
            reg = exp_fleet.load_registry(fleet_home)
            entry = reg["boards"].get(args.board)
            if not entry:
                print(f"unknown fleet board: {args.board}", file=sys.stderr)
                return 1
            body = json.loads(args.payload)
            print(json.dumps(exp_fleet.send_http(entry, args.path, body, fleet_home=fleet_home), indent=2))
        elif args.command == "collect":
            print(json.dumps(exp_fleet.collect(fleet_home, args.exp, pathlib.Path(args.dest)), indent=2))
        elif args.command == "down":
            stopped = exp_fleet.down(fleet_home, exp_id=args.exp, remove_worktrees=not args.keep_worktrees)
            print(json.dumps({"stopped": stopped}, indent=2))
        elif args.command == "vps-plan":
            loaded = exp_spec.load_spec(pathlib.Path(args.spec))
            print(json.dumps(exp_fleet.vps_dispatch_plan(args.target, loaded.id, loaded.arms, fleet_home=fleet_home), indent=2))
    except (exp_fleet.ExpFleetError, exp_spec.SpecError, ValueError) as exc:
        print(f"exp_fleet {args.command}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
