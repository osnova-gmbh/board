# Settings

Open the gear menu → Settings. The four tabs work on desktop and mobile:

- **Runs** selects the primary engine, default location, this board's fleet federation role (off, master or node; see [persistence.md](persistence.md#switching-it-on-per-board)), live local concurrency cap, cloud project, model tiers, self-update mode and merge queue overrides. The local count comes from the live process registry and starting-run reservations, excluding ORCH and cloud runs. It refreshes while Settings is open. Per-repository queue overrides use an `owner/repo` → `direct`, `trunk` or `auto` JSON object.
- **Reviews** offers Auto or an editable from/to matrix. Auto distributes reviews across available independent subscription engines. Quota, unavailable models and failed runs trigger the existing review retry path. All subscription choices, including the author if necessary, precede paid Pi. Matrix choices are preferences subject to readiness and that subscription-first rule. Review model and effort follow the coding tier. Vision reviews use the displayed order and exclude Pi.
- **Limits & Safety** shows measured ledger tokens, API-price spend estimates, measurement coverage and tracking status. Stats uses the same breakdown. Missing measurements are unknown; subscription estimates are not invoices. Pi caps stop the next run when recorded paid usage reaches the thread or day limit; they cannot bound an already running request. Subscription USD caps are not enforced. Protected-path presets include positive and negative examples; custom rules require both. The live test uses the same path matcher as enforcement, including normalized and resolved paths.
- **Decisions** keeps the existing authority classes, repository rules (including admin-merge), policy limits, production names and notification delays. Policy controls retain their immediate-save behavior; other settings and protected paths use **Save settings**.

New model defaults are Sonnet/Sol for small or normal work, Opus/Astra for large or complex work, Neon for Antigravity and DeepSeek for Pi. Explicit thread models win. An explicit `opusplan` remains supported. Optional Antigravity large models fall back to its default when empty.

Self-update **off** disables Update & Restart, **manual** allows it, and **auto** uses the existing detached canary and rollback supervisor. `BOARD_SELF_UPDATE=0` disables automatic updates at the environment level. Explicit saved modes take precedence over a legacy `BOARD_SELF_UPDATE=1`. Merge queue behavior is described in [merge-queue.md](merge-queue.md).

Settings writes preserve unrelated keys and refuse to overwrite malformed files. A multi-field save reports failures; earlier fields may already have saved. Review routing and model changes apply to the next run.

The real-server gate in `tests/browser/test_ui_e2e.py` edits all four tabs, tests protected paths, verifies disk persistence after reload and captures 1440px/390px screenshots, including the path editor. Run `BOARD_CHROMIUM=/path/to/chromium pytest tests/browser -vs` to use an installed Chromium, or install Playwright's browser normally.
