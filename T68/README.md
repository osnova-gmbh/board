# Plugin host rebases

Base `2f0ae4588af4b66037c72e64ec32b8a2c6f7f7d5` from dev/plugin-host-v2. Apply each patch separately to a clean checkout of this base with git apply --index. Each patch is independent.

| PR | Published head | Local candidate |
|---|---|---|
| #1661 | `be24c034fb90e2ee97a4ee20762881d395c6b7b0` | `82b8278b16edcb61a9210cff52669537e0f542f8` |
| #1687 | `ad389a512ae42b10050a52eeb67b4d82bbdaf87b` | `3b113d09493c8f2a0164577a8068aed4a12fba07` |
| #1689 | `77c40962acd2385effd46ad584d6febfba1a5e8b` | `41fb654167f09a7a66f1deb1affad6301934f086` |
| #1728 | `9aeca7ff5dd5e448567c2251b63a9e6b9b7fea3f` | `a149d1673f40ad9d9f2c25f608dd1ce80f46991d` |
| #1730 | `b48cd81bb7e4083d8019da75bddb8c3041d1824e` | `9e5037d4f70b8c1837ba016ed4963dda0d7ea016` |
| #1733 | `3c70af304f543529c96b9b766080f8f28a237337` | `d9a41b8ef68693659b474e085bdab196ccf174ad` |

## Overlapping changes

The lifecycle lock from #1741 (60c32054) and queue limit from #1701 (21faa797) cover parts of #1730 and #1733. The latter commit also centralizes the report reads. #1705 (a37675f0) supplies the orchestration plugin for #1661. #1777 (1e0bd1f3) supplies lazy fleet views for #1687 and #1728. The restart guard and secret handling in #1728 remain distinct.


The base includes #1779 and #1780. The fleet layer test retains mobile authentication in the security package and the new federation guard and secrets in fleet.

## Verification

Each row lists the pytest targets under tests/ for a separate candidate. Ruff passed on all six. GitHub reported conflicts on all six published heads. The first affected unit job and Ubuntu gate failed on #1728. The rerun of both jobs passed on the same head. All six published heads now have only successful or skipped checks.

| PR | Targeted pytest results | Test modules |
|---|---|---|
| #1661 | 51 passed | test_board_watchdog_e2e, test_daemon_detached, test_supervisor, test_supervisor_playbook, test_layers |
| #1687 | 73 passed after import fixes | test_core_aliases, test_layers, test_engine_table, test_engines_standalone_imports |
| #1689 | 149 passed, 4 skipped | test_store_backend, test_layers, test_decision_engine |
| #1728 | 227 passed | test_fleet_plugin, test_keyvault_az_resolve, test_index_ui, test_layers |
| #1730 | 31 passed | test_plugin_event_bus, perf/test_plugin_host_perf |
| #1733 | 49 passed | test_background_loops, test_plugin_event_bus, test_morning_report |

The core alias concurrency test failed once during development with a partially initialized dependency. It passed on reruns. The core move passed Linux and win32-targeted mypy. Windows runtime verification is outstanding.

The branch for Windows verification contains the executable core candidate for #1687. The targeted restart test passed with an orphan reaper after a stopped child remained visible in the initial run.

The launcher selection test explicitly requires the new alias test and keeps the previous limit for other matches.
