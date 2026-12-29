"""Which engine takes a thread over, in what order, and what the next engine reads: the plain part of the failover.
Pure: no board state, no lock, no settings, no board imports above the engines. board/continuity.py reads the user's
order, the accounts, the cost caps and the thread, and hands what it read to these functions as lists, sets and small
callables (and re-exports the old names).

  paid_last(engines)                      the same engines with the paid ones (Pi) moved to the end
  rotation(order, failed)                 the engines after the failed one, round to the order's start, Pi last
  out_accounts(failovers, now, account)   the accounts a thread's open failovers still mark out
  gone_until(failovers, now, account)     the same, with the latest time each one is out until
  pick_next(order, failed, usable, ...)   the next engine of the rotation that can take the thread now ('' none)
  pick_rehome(order, failed, ...)         (engine, when it is in) for a thread stuck on an engine that is out
  decider_order(order, failed, usable)    the engines the decision engine asks after one ended at its limit
  review_candidates(order)                the engines an independent review may run on, in the order they are tried
  history_text(user_messages, turns, ...) the condensed history the next engine gets
  note_text(...)                          the whole hand-over note
  row_note(moved)                         what a thread's row shows after a move
  when_text(stamp, now)                   '11:01' within the next day, '23 Dec' later"""
from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from .caps import CLAUDE, CODEX, PI
from .limits import secs

PAID_LAST = (PI,)   # the user pays extra for these: every chain asks them only after every other engine of the order
REVIEW_FALLBACK = (CLAUDE, CODEX, PI)   # tried after the user's "review" order


def _never(_engine: str) -> bool:
    return False


def _no() -> bool:
    return False


def paid_last(engines_: Iterable[str]) -> list[str]:
    """The same engines with the paid ones (Pi) moved to the end, the rest in their order (the user, 20 Dec: "If
    Claude fails, in the failover order, for every situation, Pi should be the last one because I pay extra for it")."""
    engines_ = list(engines_)
    return [e for e in engines_ if e not in PAID_LAST] + [e for e in engines_ if e in PAID_LAST]


def rotation(order: Sequence[str], failed: str) -> list[str]:
    """The engines after the failed one in the order, then from its start, Pi last; [] when the failed engine is not
    in the order (an engine the user didn't put there: the thread waits for it)."""
    o = list(order)
    if failed not in o:
        return []
    at = o.index(failed)
    return paid_last(o[at + 1:] + o[:at])


def gone_until(failovers: Iterable[Mapping[str, Any]], now: str,
               account: Callable[[str], str]) -> dict[str, str]:
    """{account: the latest time it is out until} for a thread's failovers that are not cleared and not over."""
    gone: dict[str, str] = {}
    for f in failovers:
        u = str(f.get("until") or "")
        k = account(str(f.get("from") or ""))
        if not f.get("clearedAt") and u > now and u > gone.get(k, ""):
            gone[k] = u
    return gone


def out_accounts(failovers: Iterable[Mapping[str, Any]], now: str, account: Callable[[str], str]) -> set[str]:
    """The accounts a thread's open failovers still mark out."""
    return set(gone_until(failovers, now, account))


def pick_next(order: Sequence[str], failed: str, usable: Callable[[str], bool], *,
              kept: Callable[[str], bool] = _never, spare_ok: Callable[[], bool] = _no) -> str:
    """The first engine of the rotation after `failed` that is not the failed one and that `usable` accepts; '' when
    none is. An engine `kept` holds back (a supervisor engine kept for supervision) is taken only when no other one is
    and `spare_ok()` says so; spare_ok is asked only then."""
    spare = ""
    for e in rotation(order, failed):
        if e == failed or not usable(e):
            continue
        if kept(e):
            spare = spare or e
            continue
        return e
    return spare if spare and spare_ok() else ""


def pick_rehome(order: Sequence[str], failed: str, usable: Callable[[str], bool], back: Callable[[str], str], *,
                before: str, account: Callable[[str], str], kept: Callable[[str], bool] = _never,
                spare_ok: Callable[[], bool] = _no) -> tuple[str, str]:
    """(engine, when it is in) for a thread stuck on `failed` until `before`: the first engine of the rotation, on
    another account, that `usable` accepts and that is in now (`back(e)` is ''); else the one of them that is back
    soonest, when that is before `before`; ('', '') when none is. A `kept` engine that is in now is taken only when
    `spare_ok()` says so, and then before waiting for another one."""
    later: list[tuple[str, str]] = []
    spare = ""
    for e in rotation(order, failed):
        if e == failed or account(e) == account(failed) or not usable(e):
            continue
        at = back(e)
        if kept(e):
            spare = spare or ("" if at else e)
            continue
        if not at:
            return e, ""
        if at < before:
            later.append((at, e))
    if spare and spare_ok():
        return spare, ""                         # the last resort that is in now beats waiting for another one
    if later:
        at, e = min(later)
        return e, at
    return "", ""


def decider_order(order: Sequence[str], failed: str, usable: Callable[[str], bool]) -> list[str]:
    """The user's "decider" order as written, without the one that failed and the ones `usable` refuses, Pi last."""
    return paid_last([e for e in order if e != failed and usable(e)])


def decider_default(failed: str) -> list[str]:
    """The chain when the user wrote no "decider" order: Claude after Codex, as before."""
    return [CLAUDE] if failed == CODEX else []


def review_candidates(order: Sequence[str]) -> list[str]:
    """The engines a review may move to, in the order they are tried: the user's "review" order, then the fallback, Pi
    last (duplicates are tried once)."""
    seen: list[str] = []
    for e in paid_last([*order, *REVIEW_FALLBACK]):
        if e not in seen:
            seen.append(e)
    return seen


# ---- the hand-over note ----------------------------------------------------------------------------------------------

def _one_line(text: Any) -> str:
    return " ".join(str(text or "").split())


def history_text(user_messages: Sequence[Mapping[str, Any]], turns: Sequence[Mapping[str, Any]],
                 transcript_path: str = "") -> str:
    """The condensed history the next engine gets: the user's own messages in full (the newest 12), then the given
    turns of the transcript, whatever engine ran them."""
    parts = []
    if user_messages:
        parts.append("THE USER'S MESSAGES IN THIS THREAD (oldest first):\n" + "\n".join(
            f"- {str(m.get('at') or '')[:16]}: {_one_line(m.get('text'))[:1500]}" for m in user_messages[-12:]))
    if turns:
        parts.append(f"THE LAST {len(turns)} TURNS (the board's transcript, {transcript_path}):\n" + "\n".join(
            f"- [{r.get('engine')}, {str(r.get('at') or '')[:16]}] {r.get('who')}: "
            f"{_one_line(r.get('message'))[:300]}\n  answer: "
            f"{_one_line(r.get('answer'))[-800:]}" for r in turns))
    return "\n\n".join(parts)


def note_text(*, old: str, new: str, why: str, clock: str, goal: str = "", cwd: str = "", done: str = "",
              left: str = "", history: str = "", wip: str = "", branch: str = "", to_cloud: bool = False) -> str:
    """What the next engine reads before the message: why it took over (at `clock`, 'HH:MM'), where the work stands,
    the history, the work-in-progress commit and where a cloud session's pushed work is."""
    parts = [f"(board: {old} ended at its {why} at {clock}; you continue the same thread on {new}. "
             "Don't redo or undo what is done: check the files and the history first.)",
             f"GOAL: {goal}",
             f"WHERE: {cwd}" + (f" · done so far: {done}" if done else "") + (f" · left: {left}" if left else "")]
    if history:
        parts.append(history)
    if wip:
        parts.append(f"(board: the work in progress was committed on the thread's branch as {wip}.)")
    if to_cloud:
        if branch:
            parts.append(
                f"(board: the thread ran in a {old} cloud session; its pushed work is on branch {branch} on origin. "
                f"Run `git fetch origin {branch}` and inspect the pushed branch and PR state first, then continue "
                "cleanly without redoing completed work. Any unpushed edits inside the old provider's VM cannot be read.)"
            )
        else:
            parts.append(
                f"(board: the thread ran in a {old} cloud session with no recorded pushed branch yet. "
                "Any unpushed edits inside the old provider's VM cannot be read, so inspect the pushed branch and PR "
                "state first and continue cleanly without redoing completed work.)"
            )
    elif branch:
        parts.append(f"(board: the thread ran in a cloud session; its work is pushed to branch {branch} on origin. "
                     f"Fetch it first (git fetch origin {branch}) and continue on it in a worktree of its own; any "
                     "unpushed edits inside the old provider's VM cannot be read.)")
    return "\n".join(parts)


def row_note(moved: Mapping[str, Any]) -> str:
    """What the thread's row shows after a move: 'moved from claude to codex: usage limit'."""
    if moved.get("note"):
        return str(moved["note"])                # a re-home: 'next run on claude at 11:01 (antigravity out until 23 Dec)'
    return f"moved from {moved['from']} to {moved['to']}: {moved['why']}" if moved.get("from") else ""


def local_clock(stamp: str, fmt: str = "%H:%M") -> str:
    s = secs(stamp)
    return time.strftime(fmt, time.localtime(s)) if s else ""


def when_text(stamp: str, now: str) -> str:
    """'11:01' for a time within the next day; '23 Dec' for a later one."""
    s = secs(stamp)
    if not s:
        return "its reset"
    if s - secs(now) < 20 * 3600:
        return local_clock(stamp)
    return local_clock(stamp, "%d %b").lstrip("0")
