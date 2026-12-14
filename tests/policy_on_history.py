"""Read-only: the board's own history replayed through a policy. For every permission request and every question the
board put to the user since START, it says who would decide now: the agent, the orchestrator, or the user. Use it
before changing policy.json, to see what a preset would have done with your last days.
Nothing is run and nothing is sent; the live state is only read (the board's modules work on an empty throwaway folder).

Usage:  python -I tests\\policy_on_history.py [preset name or policy file] [start, ISO Z] [--list]
        default: the policy in force (policy.json) and the last 24 hours; --list prints every item, not only the counts

What it can and cannot tell:
  permission requests   exact: the same code path the board uses (permissions.route), without any go-ahead in force,
                        so "yours" is the worst case
  questions             the board's own (a step it held back, a brake) are exact; a question the decision engine wrote
                        is read by its words: when it names no step the policy keeps for you, the board now gives it
                        back to the engine, which has to decide it or say what only you have. What the engine then
                        does is its judgment: tests\\real_engine_replay.py asks the real engine about one past run."""
import shutil
import atexit
import collections
import json
import os
import pathlib
import re
import sys
import tempfile
import time

args = [a for a in sys.argv[1:] if not a.startswith("--")]
LIST = "--list" in sys.argv
HERE = pathlib.Path(__file__).resolve().parent.parent
START = args[1] if len(args) > 1 else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 86400))
if args and args[0]:
    os.environ["BOARD_POLICY"] = args[0]
os.environ["BOARD_DATA"] = tempfile.mkdtemp(prefix="board-policy-history-")
atexit.register(shutil.rmtree, os.environ["BOARD_DATA"], True)        # the folder goes when the script ends
sys.path.insert(0, str(HERE))
from board import config, permissions, policy, textrules, useronly

assert config.DATA != HERE / "data", "the replay must never touch the real data folder"
if args and args[0] in policy.PRESETS:
    policy.FORCED = {"preset": args[0], **{k: v for k, v in policy.load().items() if k in ("production_names",)}}
pol = policy.load()
state = json.loads((HERE / "data" / "state.json").read_text(encoding="utf-8"))
log = HERE / "data" / "decisions.jsonl"
decs = [json.loads(ln) for ln in log.read_text(encoding="utf-8").splitlines() if ln.strip()] if log.exists() else []
WHO = {"allow": "nobody: let through", "deny": "nobody: refused, the agent is told what to do", "card": "you",
       "orchestrator": "the orchestrator"}


def flat(x: object, n: int = 150) -> str:
    return textrules.short(" ".join(str(x or "").split()), n)


def titles(classes: list[str]) -> str:
    return ", ".join(policy.BY_ID[c].title for c in classes if c in policy.BY_ID) or "-"


print(f'policy: preset "{pol["preset"]}"' + (f', {len(pol["moved"])} classes moved' if pol.get("moved") else "")
      + f' · production names: {", ".join(pol["production_names"]) or "none"} · since {START}')
by_tier = collections.Counter(policy.tier(c.id, pol) for c in policy.CLASSES)
print(f"  {by_tier[policy.T]} kinds of step are the agent's own, {by_tier[policy.O]} the orchestrator's, {by_tier[policy.U]} yours")

# ---- permission requests ------------------------------------------------------------------------------------------
perms = [p for p in state.get("permissions") or [] if (p.get("at") or "") >= START]
then = collections.Counter()
now: collections.Counter = collections.Counter()
moved: collections.Counter = collections.Counter()
yours: list[str] = []
for p in perms:
    t = dict(state["threads"].get(str(p.get("thread") or "")) or {})
    t.pop("goAheads", None)
    was_card = not p.get("auto")
    then["a card for you" if was_card else "answered by a board rule"] += 1
    what, more = permissions.route(t or None, p)
    classes = list((more.get("policy") or {}).get("classes") or more.get("classes") or [])
    now[WHO[what]] += 1
    if was_card:
        moved[WHO[what]] += 1
    line = f"  {p.get('thread')} {p.get('tool')}: {flat((p.get('input') or {}).get('command') or p.get('input'), 110)}"
    if what == "card":
        yours.append(f"{line}\n      -> yours: {titles(classes) or (more.get('policy') or {}).get('why') or 'no rule covers it'}")
    elif LIST:
        print(f"{line}\n      -> {WHO[what]}" + (f" ({titles(classes)})" if classes else ""))
print(f"\nPERMISSION REQUESTS: {len(perms)}")
print("  then: " + " · ".join(f"{n} {k}" for k, n in then.most_common()))
print("  now:  " + " · ".join(f"{n} {k}" for k, n in now.most_common()))
if then["a card for you"]:
    print(f"  of the {then['a card for you']} cards you got: " + " · ".join(f"{n} -> {k}" for k, n in moved.most_common()))
if yours:
    print("  still your card (without any go-ahead in force):")
    print("\n".join(yours))

# ---- questions ----------------------------------------------------------------------------------------------------
asks = [d for d in decs if (d.get("at") or "") >= START and d.get("decision") in ("ask-user", "pause")]
HELD = re.compile(r"(?is)needs your yes:\s*(.+?)(?:\s+Go ahead\?\s*)?$")
BRAKE = re.compile(r"(?i)(\d+) engine decisions in the last hour|(\d+) (?:automatic )?(?:continues?|steps?) in a row|\$\s?(\d+(?:\.\d+)?)")
out: collections.Counter = collections.Counter()
kept: list[str] = []
for d in asks:
    src = d.get("source") or "engine"
    ask = d.get("ask_user") or ""
    head = f"  {d.get('thread')} {(d.get('at') or '')[11:16]} [{src}]"
    if src == "brake" or d.get("brake"):
        m = BRAKE.search(d.get("reason") or "")
        n = float(next((g for g in (m.groups() if m else ()) if g), 0) or 0)
        name = ("decisions_per_hour" if m and m.group(1) else "continues_without_you" if m and m.group(2) else "agent_cost_per_hour")
        if n and n < policy.limit(name):
            out["a limit that this policy sets higher: no stop"] += 1
            verdict = f"no stop ({n:g} is under the limit of {policy.limit(name):g})"
        else:
            out["yours: a limit of the policy was reached"] += 1
            verdict = "yours: the limit holds"
            kept.append(f"{head} {flat(d.get('reason'))}\n      -> {verdict}")
    elif src in ("rule", "guard"):
        m = HELD.search(ask)
        step = m.group(1) if m else ask
        theirs = useronly.user_classes(step, pol)
        if theirs:
            out["yours: the step the board held back is one the policy keeps for you"] += 1
            verdict = "yours: " + titles(list(theirs))
            kept.append(f"{head} {flat(step)}\n      -> {verdict}")
        else:
            out["a step the board held back that is no longer yours: it is sent"] += 1
            verdict = "sent to the thread (" + (titles(useronly.named_classes(step, pol)) or "names no step") + ")"
    else:
        # as decisions.ask_not_users reads a question: what a yes to it would have done
        text = ". ".join([ask, d.get("asked") or ""])
        direct = [c for c in useronly.affirmed(text, pol) if policy.tier(c, pol) == policy.U]
        named = useronly.named_classes(text + " " + (d.get("reason") or ""), pol)
        theirs = [c for c in named if policy.tier(c, pol) == policy.U]
        if direct:
            out["yours: the question asks for a step the policy keeps for you"] += 1
            verdict = "yours: " + titles(direct)
            kept.append(f"{head} {flat(ask)}\n      -> {verdict}")
        elif theirs:
            out["given back to the engine once: it only mentions something that is yours (the engine may name its class)"] += 1
            verdict = "given back once (mentions: " + titles(theirs) + ")"
            kept.append(f"{head} {flat(ask)}\n      -> {verdict}")
        else:
            out["given back to the engine to decide: it asks for nothing that is yours"] += 1
            verdict = "given back to the engine (" + (titles(named) or "names no step") + ")"
    if LIST and not verdict.startswith(("yours", "given back once")):
        print(f"{head} {flat(ask or d.get('reason'))}\n      -> {verdict}")
print(f"\nQUESTIONS THE BOARD PUT TO YOU: {len(asks)}")
for k, n in out.most_common():
    print(f"  {n:4d}  {k}")
if kept and LIST:
    print("  the ones that stay with you:")
    print("\n".join(kept))
# ---- steps the rules gave no class ---------------------------------------------------------------------------------
# The command hook's own log (data/logs/policy-hook-unread.log) has one line for each git, gh, docker, ssh, curl, cloud-CLI
# or infrastructure-tool step it saw without a class: "<time> <program> [<subcommand>]". Since the hook asks the board about
# the steps that reach another machine or an account (policy.reaching_out), this says how many more questions that is.
# The log holds the program and subcommand only, so a gh or az step that only reads (gh pr view) can't be told from a
# change: those count as asks here, which makes the number an upper bound. A line that already ends in " ask" was one.
unread_log = HERE / "data" / "logs" / "policy-hook-unread.log"
seen: collections.Counter = collections.Counter()
if unread_log.exists():
    for ln in unread_log.read_text(encoding="utf-8").splitlines():
        at, _, name = ln.partition(" ")
        if at >= START and name:
            seen[name.removesuffix(" ask")] += 1
would = {n: c for n, c in seen.items() if policy.reaching_out(n + (" x" if n in ("git", "gh") else ""), pol)}
print(f"\nSTEPS WITHOUT A CLASS THE HOOK SAW: {sum(seen.values())} (reading the hook's unread log)")
print(f"  would now be a question for the board (upper bound): {sum(would.values())}")
for n, c in sorted(would.items(), key=lambda kv: -kv[1])[:15]:
    print(f"  {c:4d}  {n}")

again = collections.Counter(d.get("decision") for d in decs if (d.get("at") or "") >= START)
print(f"\n  (the log of that time also holds {again['re-ask']} repeats of a question already open, {again['park']} parked, "
      f"{again['complete']} offered as done, {again['continue']} sent on by the orchestrator)")
