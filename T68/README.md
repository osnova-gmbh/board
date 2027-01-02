# Plugin host rebases

Base `bf6fd2504df0506c36fc44a9afdf34f411116a14` from dev/plugin-host-v2. Apply each patch separately to a clean checkout of this base with git apply --index. Each patch is independent.

| PR | Published head | Local candidate |
|---|---|---|
| #1661 | `be24c034fb90e2ee97a4ee20762881d395c6b7b0` | `c5a90d6bad4ab80a4fa6fa4238cb46d9bfddb6dd` |
| #1687 | `ad389a512ae42b10050a52eeb67b4d82bbdaf87b` | `6642dc2374e6edba422e58766eb9d06508e1d3e2` |
| #1689 | `77c40962acd2385effd46ad584d6febfba1a5e8b` | `4f3aead9f0c4c1eb794702ea214c906886c7bc41` |
| #1728 | `9aeca7ff5dd5e448567c2251b63a9e6b9b7fea3f` | `1074450290b4f5f6491306ede0d59f1ffd82c8b9` |
| #1730 | `b48cd81bb7e4083d8019da75bddb8c3041d1824e` | `6269fa95ff6c6678438e6c9557ec0234b18df32b` |
| #1733 | `3c70af304f543529c96b9b766080f8f28a237337` | `79485ab5ba6fc3678a89130cbccb6662318d054e` |

## Overlapping changes

The lifecycle lock from #1741 (60c32054) and queue limit from #1701 (21faa797) cover parts of #1730 and #1733. The latter commit also centralizes the report reads. #1705 (a37675f0) supplies the orchestration plugin for #1661. #1777 (1e0bd1f3) supplies lazy fleet views for #1687 and #1728. The restart guard and secret handling in #1728 remain distinct.


The base advanced with #1778. The only new file is a browser test. The six patches still match the rebased trees byte for byte.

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
