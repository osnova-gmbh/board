# Cards that reached the user, and which did not have to (13 Dec)

The user's intent: the orchestrator decides every step put to it (approving is not required), and a step reaches the user
only when the policy keeps it for them. This audit counts what really happened over the three days up to 13 Dec 15:00 UTC.

## How to repeat it

`tests/cards_reached_user_replay.py` reads a copy of `data/state.json` and `data/decisions.jsonl` (made with full share
mode: the board keeps both files open) and prints every figure below that is mechanical. It writes nothing and runs
nothing. Set `BOARD_POLICY` to the user's policy file to read the commands with their own production names; the default,
the hands-off preset, does not know them and shows their steps as ordinary ones in its "today" column.

```
python -I tests\cards_reached_user_replay.py STATE_COPY DECISIONS_COPY 2026-12-10T12:00:00Z 2026-12-13T15:00:00Z
```

## The two windows, and why the figures differ from the architecture review

| window | steps put to the orchestrator | allow | deny | second look sent to the user | user's own words as the yes | other |
|---|---|---|---|---|---|---|
| 3 Dec to 13 Dec 11:51 (the review's) | 492 | 438 | 11 | 28 cards | 14 | 1 user |
| 10 Dec 12:00 to 13 Dec 15:00 (this audit's) | 480 | 420 | 16 | 30 cards | 14 | none |

The review's 492, 438 and 11 are the first row, reproduced exactly. This audit looks at the last three days only, which is
why its row has fewer steps and a few more denies. In both windows the orchestrator decided every step it was given: the
steps that became a card are its own answer ("the user's"), and the 28 and 30 are the ones it passed on.

## Cards that reached the user, 10 Dec 12:00 to 13 Dec 15:00

34 cards: 11 allowed by the user, 3 denied, 18 unanswered and 2 expired. By kind: 9 rewriting shared history, 9 changing
production, 8 changing this PC's setup, 3 skipping a safety check, 3 changing or reading out credentials, one each of
deleting data and pushing to the main branch.

The script counts, with no judgement: 13 never looked at by the orchestrator, 5 repeats of a command already carded in the
same thread, 9 remote-branch deletes (one of them a false positive of the plain word match). Which cards were needed is a
judgement; reading each of the 34, the audit's split is **10 needed, 24 not**:

- needed (10): the production merges of two pull requests in a repository the user keeps, production docker steps, a
  scheduled-task rewrite beyond the asked restart, a copy of a state file that can hold secrets, a fast-forward of the live
  board's own folder, an Azure resource-group delete, a read-out of a pilot's credentials, a force push of a rewritten branch;
- not needed (24):
  - 8 deletions of remote branches the thread had made or merged (the board could not confirm who made them);
  - 8 steps the rules misread: 5 reads or copies of a policy file in a scratch folder, a plain `gh pr create`, a script
    that uses an existing token, and a bare `git push`;
  - 6 repeats of a step already carded (4 for one pull request, 2 for docker steps);
  - 2 admin merges the user had already told the agent to make.

## What was fixed because of it

- A second look has its own cap of 60 per run (was 15, shared): four cards of one read-heavy run were never looked at.
- A call to a route the board opens to agents (closing threads, wait, review limit, the stats and github reads) is no
  credentials step.
- Looking at a rights file, or naming it in a text, is no change of the PC's setup (`policy.rights_changed`).

Left as it was, on purpose: the ownership of a remote branch (the board cannot tell whose it is) and the repeat cards for
one step. They are the user's to weigh against the risk of the board deleting a branch it did not create.
