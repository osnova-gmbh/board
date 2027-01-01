"""Experiment engine CLI: validate specs, run replay benchmarks or DAG arms on boards, write ablations, render summary."""
from __future__ import annotations

import argparse
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from board.experiments import adapters, fleet, runner, spec  # noqa: E402


def _build_adapter(args: argparse.Namespace) -> adapters.ExperimentDispatchAdapter:
    """One board, one board per arm, or a federation through a master board, from the run-dag flags."""
    common = {
        "allow_live_board": args.allow_live_board,
        "relay_via": args.relay_via,
        "relay_key_file": args.relay_key_file or None,
    }
    arm_urls: dict[str, str] = {}
    for item in args.arm_url:
        arm, sep, url = item.partition("=")
        if not sep or not arm.strip() or not url.strip():
            raise ValueError(f"--arm-url must be ARM=URL: {item!r}")
        arm_urls[arm.strip()] = url.strip()
    federated = [b.strip() for b in args.federated_boards.split(",") if b.strip()]
    if arm_urls:
        return adapters.FederatedExperimentAdapter(
            arm_adapters={arm: adapters.HttpDagAdapter(url, name=arm, **common) for arm, url in arm_urls.items()}
        )
    if not args.board_url and not args.dry_run:
        raise ValueError("run-dag needs --board-url or --arm-url (or --dry-run to plan only)")
    master = adapters.HttpDagAdapter(args.board_url, **common)
    if federated:
        return adapters.FederatedExperimentAdapter(master=master, federated_boards=federated)
    return master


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

    d = sub.add_parser("run-dag", help="run a spec's arms as DAGs on one board, per-arm boards or a federation")
    d.add_argument("spec")
    d.add_argument("--tasks", required=True, help="JSON file: a list of tasks {id, title, prompt, depends_on?}")
    d.add_argument("--board-url", default="", help="board base URL (a master board when --federated-boards is given)")
    d.add_argument("--arm-url", action="append", default=[], metavar="ARM=URL", help="run one arm on its own board")
    d.add_argument("--federated-boards", default="", help="comma-separated federated board names for the master")
    d.add_argument("--relay-via", default="", help="relay driver name for X-Board-Relay signing")
    d.add_argument("--relay-key-file", default="", help="the board's relay key file (the driver key is derived)")
    d.add_argument("--allow-live-board", action="store_true", help="allow production ports 7820/7821 on purpose")
    d.add_argument("--dry-run", action="store_true", help="plan the DAGs only; send nothing")
    d.add_argument("--write-result", action="store_true", help="write result.yaml beside the spec")
    d.add_argument("--timeout", type=float, default=600.0, help="seconds to wait for each arm's threads")

    a = sub.add_parser("ablate", help="write single-factor ablation specs for a bundle spec's winning arm")
    a.add_argument("spec")
    a.add_argument("--winner", required=True)
    a.add_argument("--baseline", default="")
    a.add_argument("--id-prefix", default="A")
    a.add_argument("--out-dir", default="", help="write one <id>.json per ablation here (default: print them)")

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
        elif args.command == "run-dag":
            spec_path = pathlib.Path(args.spec)
            loaded = spec.load_spec(spec_path)
            tasks = json.loads(pathlib.Path(args.tasks).read_text(encoding="utf-8"))
            if not isinstance(tasks, list) or not all(isinstance(t, dict) for t in tasks):
                raise ValueError("--tasks must hold a JSON list of task objects")
            adapter = _build_adapter(args)
            res = runner.run_dag_experiment(
                loaded, tasks, adapter=adapter, ledger_path=ledger,
                exp_dir=spec_path.parent if args.write_result else None, dry_run=args.dry_run, timeout_s=args.timeout,
            )
            print(json.dumps(res.to_dict(), indent=2))
            return 0 if res.verdict != "invalid" else 1
        elif args.command == "ablate":
            loaded = spec.load_spec(pathlib.Path(args.spec))
            specs = spec.generate_ablation_specs(
                loaded, winner_arm=args.winner, baseline_arm=args.baseline, id_prefix=args.id_prefix
            )
            written: list[str] = []
            if args.out_dir:
                out_dir = pathlib.Path(args.out_dir)
                out_dir.mkdir(parents=True, exist_ok=True)
                for item in specs:
                    path = out_dir / f"{item['id']}.json"
                    path.write_text(json.dumps(item, indent=2) + "\n", encoding="utf-8")
                    written.append(str(path))
            print(json.dumps({"ok": True, "parent": loaded.id, "count": len(specs), "written": written,
                              "specs": specs if not args.out_dir else [s["id"] for s in specs]}, indent=2))
        elif args.command == "summary":
            md = runner.render_summary_md(ledger)
            if args.out:
                out_path = pathlib.Path(args.out)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(md, encoding="utf-8")
            else:
                print(md, end="")
    except (spec.SpecError, fleet.ExpFleetError, adapters.AdapterError, ValueError, OSError) as exc:
        print(f"experiment {args.command}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
