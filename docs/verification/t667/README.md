# T667 verification packet

This documentation-only packet records the local verification and production-trial preparation requested by decision xffgfmhv. It does not implement fixes or authorize production actions.

- [Results](RESULTS.md): three confirmed failures and three passing controls.
- [Evidence ledger](LEDGER.json), [inputs and observations](observed-results.json), [real Git-derived facts](git-derived-inputs.json), [decision journal](decisions.jsonl).
- [Production trial and rollback plan](PRODUCTION_TRIAL.md): exact future action, known/unknown versions, required access and NO-GO conditions.
- [Read-only operator inventory source](operator_inventory.md), [reproducer source](reproduce-v2.md), [reload source](reload_probe-v2.md).
- [Saved denial/cancellation record](DENIAL_AND_CANCELLATION.json) and [redacted original 403 excerpt](saved-denial-excerpt.json). The denied model route was not retried.

Application tested: 5ba20146f38a75bef2ad784c692b7bce148aec25. Real HTTP, bare Git refs/reflogs, production functions and SQLite were used with controlled local inputs. External model calls in this audit: zero. No production data or secrets are included. The full isolated database and HTTP captures remain in the cloud artifact directory named in RESULTS.md; they are not committed here.

A successful reproducer process means the audit completed. It does not turn the three failed acceptance requirements into passes. No new PR or duplicate merge request is part of this packet.

## Reproduce in a fresh directory

Fetch the configured repository and create an isolated detached worktree at the exact tested candidate:

```sh
git fetch origin main
git worktree add --detach /tmp/t667-replay-source 5ba20146f38a75bef2ad784c692b7bce148aec25
```

Save the Python code blocks in `reproduce-v2.md` and `reload_probe-v2.md` as `.py` files. Use the project's normal Python dependencies. Choose a **new empty** evidence directory for each run, set `T667_AUDIT_DIR` to that directory and `T667_SOURCE_ROOT` to the detached source worktree, then run the saved reproducer and reload probe. The packaged reproducer embeds the identical local-service fixture used in the audit; it needs no earlier T667 temporary directory. These commands create only local fixtures and do not call model or production queue endpoints.

The operator inventory helper is independently portable: save the code block in `operator_inventory.md` as `operator_inventory.py` and use the explicit paths and read-only workflow in `PRODUCTION_TRIAL.md`.

Latest continuation: [current-main replay](CURRENT_MAIN_REPLAY.md) reproduces the same three failures on `97b02cc04b2d0c516694d2337ea9fbe1fd721dff`. Retained request/proposal/decision inputs are in `current-main-replay/`. No application fix or deployment is claimed.
