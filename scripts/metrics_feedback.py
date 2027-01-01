"""The metrics feedback loop from the command line (board/metrics_feedback.py), against any board data folder.

    python -I scripts/metrics_feedback.py boundaries --data <folder>
    python -I scripts/metrics_feedback.py sync-history --data <folder> --repo <checkout> [--read-only]
    python -I scripts/metrics_feedback.py evaluate --data <folder> --repo <checkout> --read-only --out r.json --md-out r.md
    python -I scripts/metrics_feedback.py evaluate --data <folder> --from 2026-12-20 --mid 2026-12-27 --to 2027-01-01
    python -I scripts/metrics_feedback.py federated --data <folder> --days 7

The board package is imported with BOARD_DATA pointed at a throwaway folder, so the import itself never touches the
folder analysed; every read goes to --data explicitly. --read-only writes nothing into --data (no boundary backfill,
no kept report). evaluate --mode agent asks the running board (--board-url) to start the evaluation thread: that
route is the orchestrator's and the page's, so run it from the orchestrator's shell.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import tempfile
import urllib.request
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _board() -> Any:
    os.environ["BOARD_DATA"] = tempfile.mkdtemp(prefix="board-metrics-feedback-cli-")
    sys.path.insert(0, str(ROOT))
    from board import metrics_feedback
    return metrics_feedback


def _write(path: str, text: str) -> None:
    p = pathlib.Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("boundaries", "sync-history", "evaluate", "federated"):
        p = sub.add_parser(name)
        p.add_argument("--data", required=True, help="the board data folder to read")
        p.add_argument("--repo", default="", help="a checkout of the board repository (main's history)")
        p.add_argument("--read-only", action="store_true", help="write nothing into --data")
        p.add_argument("--out", default="", help="write the JSON result here")
        if name == "evaluate":
            p.add_argument("--md-out", default="", help="write a Markdown summary here")
            p.add_argument("--mode", choices=("deterministic", "agent"), default="deterministic")
            p.add_argument("--from", dest="lo", default="")
            p.add_argument("--mid", default="")
            p.add_argument("--to", dest="hi", default="")
            p.add_argument("--boundary-index", type=int, default=None)
            p.add_argument("--board-url", default=f"http://127.0.0.1:{os.environ.get('BOARD_PORT') or 7820}")
        if name == "federated":
            p.add_argument("--days", type=float, default=7.0)
    args = ap.parse_args(argv)
    mf = _board()
    data = pathlib.Path(args.data).resolve()
    if not data.is_dir():
        print(f"no such data folder: {data}", file=sys.stderr)
        return 2
    repo = args.repo or None
    result: object
    if args.cmd == "boundaries":
        result = mf.load_release_boundaries(data)
    elif args.cmd == "sync-history":
        rows = mf.sync_release_boundaries_from_history(data, repo_dir=repo, write=not args.read_only)
        result = {"boundaries": rows, "points": mf.release_points(rows), "written": not args.read_only}
    elif args.cmd == "federated":
        import time
        hi = time.time()
        result = mf.aggregate_federated_metrics([mf.LocalMetricsCollector(data, "local")], hi - args.days * 86400, hi)
    else:
        from board import periods
        if args.mode == "agent":
            body = {"mode": "agent", **({"from": args.lo, "mid": args.mid, "to": args.hi} if args.lo and args.mid and args.hi else {}),
                    **({"boundary_index": args.boundary_index} if args.boundary_index is not None else {})}
            if not args.board_url.startswith(("http://", "https://")):
                print("--board-url must be an http(s) address", file=sys.stderr)
                return 2
            req = urllib.request.Request(  # noqa: S310 - http(s) only, checked above
                args.board_url.rstrip("/")
                + "/api/metrics/feedback/evaluate", data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json", "Origin": args.board_url.rstrip("/")})
            with urllib.request.urlopen(req, timeout=120) as r:  # noqa: S310 - the board's own loopback address
                result = json.loads(r.read().decode("utf-8"))
        else:
            kw: dict[str, object] = {"repo_dir": repo}
            if args.lo and args.mid and args.hi:
                lo, mid, hi = (periods.parse_time(v, 0) for v in (args.lo, args.mid, args.hi))
                kw.update(prior_lo=lo, prior_hi=mid, cur_lo=mid, cur_hi=hi)
            else:
                kw["boundary_index"] = args.boundary_index
            try:
                report = mf.analyze_release_period(data, **kw)
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                return 2
            if not args.read_only:
                folder = data / mf.REPORT_DIR
                folder.mkdir(parents=True, exist_ok=True)
                report["id"] = f"mfe_{int(report['periods']['current']['to'])}_{report['fingerprint'][:8]}"
                (folder / f"{report['id']}.json").write_text(json.dumps(report, indent=1, sort_keys=True), encoding="utf-8")
            if args.md_out:
                _write(args.md_out, mf.render_markdown(report))
            result = report
    text = json.dumps(result, indent=1, sort_keys=True, default=str)
    if args.out:
        _write(args.out, text)
        print(f"wrote {args.out}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
