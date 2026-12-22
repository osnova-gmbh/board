"""The fleet tool, run by hand (docs/fleet.md): create, provision, health, status and delete the board's servers.

  uv run python -I scripts/fleet.py create board-2 --ssh-key ~/.ssh/id_board.pub --admin-ip 203.0.113.7 \\
      --label role=worker -- --type <size>
  uv run python -I scripts/fleet.py provision board-2 --commit <full 40-character commit>
  uv run python -I scripts/fleet.py health board-2
  uv run python -I scripts/fleet.py status [--json]
  uv run python -I scripts/fleet.py delete board-2
  uv run python -I scripts/fleet.py drain board-2 [--wait 3600]     # take no new threads, wait until none run
  uv run python -I scripts/fleet.py undrain board-2
  uv run python -I scripts/fleet.py snapshot board-2                # an image of the drained machine
  uv run python -I scripts/fleet.py delete board-2 --server         # delete the server (drained, snapshotted, idle)
  uv run python -I scripts/fleet.py recreate board-2 --ssh-key ~/.ssh/id_board.pub --admin-ip 203.0.113.7
  uv run python -I scripts/fleet.py autoscale [--dry-run] [--loop]

The registry is the fleet_machines table of BOARD_DATA/board.db (--data names another folder). Exit codes: 0 done,
1 refused or failed (the reason is printed), 2 wrong arguments.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from board import fleet, fleet_autoscale, fleet_lifecycle  # noqa: E402


def _status_line(v: dict) -> str:
    labels = ",".join(f"{k}={x}" for k, x in sorted(v["labels"].items())) or "-"
    pin = v["pinned"] or "-"
    running = v["running"] or "-"
    drift = "" if not v["pinned"] or not v["running"] or v["onPin"] else "  (not on its pin)"
    return f"{v['name']:<20} {v['state']:<12} pin {pin:<8} runs {running:<8} {labels}{drift}"


def _autoscale(reg: fleet.Registry, db: Path, *, dry_run: bool, loop: bool) -> int:
    s = fleet_autoscale.settings_from()
    if not s.autoscale and not dry_run:
        print('fleet autoscale: off. Set "fleet": {"autoscale": true} in board-settings.json, or pass --dry-run.')
        return 0
    ledger = fleet_autoscale.Ledger(db)
    try:
        while True:
            for d in fleet_autoscale.run_loop(reg, ledger, db, once=True, dry_run=dry_run or None):
                print(f"{'(dry run) ' if d.dry_run else ''}{d.action}{' ' + d.machine if d.machine else ''}: {d.reason}")
            if not loop:
                return 0
            time.sleep(max(1.0, s.interval_minutes * 60))
            s = fleet_autoscale.settings_from()
    except KeyboardInterrupt:
        return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", default=os.environ.get("BOARD_DATA") or str(ROOT / "data"))
    ap.add_argument("--root", default=str(ROOT), help=argparse.SUPPRESS)      # the folder holding deploy/vps (tests)
    sub = ap.add_subparsers(dest="command", required=True)
    c = sub.add_parser("create", help="run the deployment folder's create script and register the machine")
    c.add_argument("name")
    c.add_argument("--ssh-key", required=True)
    c.add_argument("--admin-ip", required=True)
    c.add_argument("--tailnet-host", default="", help="its tailnet name (default: the machine's name)")
    c.add_argument("--label", action="append", default=[], help="key=value; only role, pool, tier, purpose")
    c.add_argument("extra", nargs="*", help="after --: passed on to the create script")
    p = sub.add_parser("provision", help="pin the machine's board to one commit and restart it")
    p.add_argument("name")
    p.add_argument("--commit", required=True)
    h = sub.add_parser("health", help="read /api/health over the tailnet")
    h.add_argument("name", nargs="?", help="default: every machine")
    s = sub.add_parser("status", help="the registry, as a page shows it")
    s.add_argument("--json", action="store_true")
    s.add_argument("--all", action="store_true", help="with deleted machines")
    d = sub.add_parser("delete", help="retire a machine that runs no thread and holds no unpushed work; "
                                      "with --server also delete the server itself")
    d.add_argument("name")
    d.add_argument("--server", action="store_true",
                   help="delete the server at the provider too: needs a drain and a snapshot taken after it")
    d.add_argument("--without-snapshot", action="store_true",
                   help="with --server: delete although no snapshot was taken after the drain (the disk is gone)")
    dr = sub.add_parser("drain", help="the machine's board takes no new threads; wait until none run")
    dr.add_argument("name")
    dr.add_argument("--wait", type=float, default=0, metavar="SECONDS", help="how long to wait for running threads")
    dr.add_argument("--interval", type=float, default=15, metavar="SECONDS")
    ud = sub.add_parser("undrain", help="the machine's board takes threads again")
    ud.add_argument("name")
    sn = sub.add_parser("snapshot", help="an image of a drained machine, through the provider adapter")
    sn.add_argument("name")
    rc = sub.add_parser("recreate", help="a deleted machine again, from its latest snapshot")
    rc.add_argument("name")
    rc.add_argument("--ssh-key", required=True)
    rc.add_argument("--admin-ip", required=True)
    rc.add_argument("extra", nargs="*", help="after --: passed on to the create script")
    au = sub.add_parser("autoscale", help="look at the signals once (or --loop) and scale the fleet by the rules")
    au.add_argument("--dry-run", action="store_true", help="only log what it would do; create and delete nothing")
    au.add_argument("--loop", action="store_true", help="repeat every fleet.interval_minutes (default: one look)")
    a = ap.parse_args(argv)

    reg = fleet.Registry(Path(a.data) / "board.db")
    life = fleet_lifecycle.Lifecycle(reg)
    try:
        if a.command == "create":
            m = fleet.create(reg, a.name, ssh_key=a.ssh_key, admin_ip=a.admin_ip, tailnet_host=a.tailnet_host,
                             labels=fleet.parse_labels(a.label), extra=a.extra, root=Path(a.root))
            print(f"{m['name']}: created; next: run the setup of docs/vps.md, then provision it")
        elif a.command == "provision":
            m = fleet.provision(reg, a.name, a.commit)
            print(f"{m['name']}: pinned to {m['pinned_commit'][:12]}")
        elif a.command == "health":
            names = [a.name] if a.name else [m["name"] for m in reg.all()]
            bad = 0
            for name in names:
                m = fleet.health(reg, name)
                bad += m["state"] != "healthy"
                print(_status_line(fleet.view(m)))
            return 1 if bad else 0
        elif a.command == "status":
            views = [fleet.view(m) for m in reg.all(include_deleted=a.all)]
            if a.json:
                print(json.dumps(views, indent=2))
            else:
                print("\n".join(_status_line(v) for v in views) or "no machines in the fleet")
        elif a.command == "autoscale":
            return _autoscale(reg, Path(a.data) / "board.db", dry_run=a.dry_run, loop=a.loop)
        elif a.command == "delete" and (a.server or a.without_snapshot):
            if not a.server:
                ap.error("--without-snapshot goes with --server")
            m = fleet_lifecycle.delete_server(life, a.name, root=Path(a.root),
                                              without_snapshot=a.without_snapshot)
            print(f"{m['name']}: server deleted and retired from the fleet; recreate brings it back from its snapshot")
        elif a.command == "delete":
            m = fleet.delete(reg, a.name)
            print(f"{m['name']}: deleted from the fleet. The server still runs and bills: delete --server removes it "
                  "(after a drain and a snapshot).")
        elif a.command == "drain":
            r = fleet_lifecycle.drain(life, a.name, wait=a.wait, interval=a.interval)
            if r["settled"]:
                print(f"{a.name}: drained, no thread runs on it")
            else:
                print(f"{a.name}: draining, still running: {', '.join(r['running'])} (run drain --wait again)")
                return 1
        elif a.command == "undrain":
            fleet_lifecycle.undrain(life, a.name)
            print(f"{a.name}: takes threads again")
        elif a.command == "snapshot":
            snap = fleet_lifecycle.snapshot(life, a.name, root=Path(a.root))
            print(f"{a.name}: snapshot {snap['image']} taken")
        elif a.command == "recreate":
            m = fleet_lifecycle.recreate(life, a.name, ssh_key=a.ssh_key, admin_ip=a.admin_ip, extra=a.extra,
                                       root=Path(a.root))
            print(f"{m['name']}: new server from its latest snapshot. Next: rejoin the tailnet, then undrain, "
                  "then health (docs/fleet.md)")
    except fleet.FleetError as exc:
        print(f"fleet {a.command}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
