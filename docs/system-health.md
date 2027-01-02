# System health and cooldown

System Health is a built-in `BoardPlugin`, registered beside Storage Manager.
It uses the same manifest, context, start/stop, tick, status, card, action, toggle,
and per-plugin `data.json` persistence contracts. It is enabled by default and
samples through the existing plugin scheduler in Board's unified process. No
separate watchdog or supervisor service is needed or installed.

The plugin declares the `local-admission` capability. Plugins with it run
wherever local work runs: a fleet worker (`BOARD_FLEET_MODE=1`) starts and ticks
them while its other plugins, cleanup and housekeeping stay off. They tick on a
scheduler lane of their own, so a slow plugin never delays their readings.

`GET /api/plugins?id=system-health` exposes the plugin and its standard card;
`GET /api/health/system` returns its cached telemetry, `running` flag, the
reading's age (`age_s`, `stale`), unavailable sensors, effective cooldown
thresholds, the admission decision (`admission`), and the last sampling and
saving errors (`sample_error`, `persist_error`). The plugin samples on every
scheduler round, about every ten seconds. A missing utility, inaccessible
sensor, unsupported metric, or command timeout leaves that metric unavailable.
The endpoint has the same browser authentication as the other Board endpoints.

Linux reads CPU thermal zones under `/sys/class/thermal`, CPU chips from
`sensors -j` when installed, RAM and swap from `/proc/meminfo`, and load average.
Windows reads thermal performance counters (`_TZ.THRM` included), falling back
to ACPI temperatures, and reads RAM and pagefiles through CIM. The thermal
performance counter is Kelvin; the ACPI counter is tenths of Kelvin. Windows
does not have Unix load averages: `load_average` stays null and `load_per_cpu`
reports average CPU utilization plus processor queue length per logical CPU,
identified by `load_source: windows_cpu_demand`.

When present, `nvidia-smi` supplies each GPU's UUID, temperature, utilization,
power, and used, free, and total VRAM. Free disk space refers to the filesystem
holding Board's data. Virtual machines often expose neither CPU nor GPU
temperatures.

Set `health_guard` in `board-settings.json` to override these defaults:

| Setting | Default | Effect |
| --- | ---: | --- |
| `gpu_temp_warn` | 80 C | Limit new local work to one concurrent run |
| `gpu_temp_pause` | 88 C | Pause new local launches |
| `cpu_temp_warn` | 85 C | Limit new local work to one concurrent run |
| `cpu_temp_pause` | 95 C | Pause new local launches |
| `min_ram_free_mb` | 1024 MB | Pause new local launches below this value |
| `max_load_per_cpu` | 2 | Pause new local launches above this value |

Zero disables a threshold. Invalid values use the default. A thermal pause
recovers below the warning temperature to prevent repeated stop/start cycles.
Each GPU is tracked by its UUID (its index when it has none): a card that paused
stays paused until that same card reads cool, even when other cards are cool or
the card stops reporting. A CPU that stops reporting after a critical reading
stays paused the same way. Queued work resumes through the normal queue sweep.
Existing runs, cloud work, and the orchestrator's control channel continue. The
existing `local_free_mb_min` admission rule still applies independently.

A reading older than one minute is stale: new local work waits for a fresh one,
and the card and Supervisor's digest say so. Protection runs from the plugin's
memory; when `data.json` cannot be written the card shows the error and the
cooldown keeps working.

Supervisor's summary includes plugin telemetry and its digest includes warning
cards. The plugin emits events only when its admission decision changes. Core
admission uses the plugin host's optional cached admission hook, without running
sensors or taking the plugin registry lock while holding the Board store lock.
Queue sweeps leave cooldown waits intact without spending failure retries.
Existing process monitoring and cancellation continue through Board's unified
runtime.

Disable System Health with its standard plugin toggle to stop sampling and
remove its admission checks. `plugins.system-health` can also override individual
thresholds, taking precedence over the top-level `health_guard` values. Standard
plugin actions support sampling on demand. Registration and status reads never
start background work. Test data directories suppress automatic plugin startup
unless explicitly enabled through the plugin host.

Linux setup keeps the existing single `board.service` installation. With no
existing swap it creates a persistent
4 GB `/swapfile` and sets `vm.swappiness=10`. It refuses to overwrite an unknown
existing file. Security updates cannot reboot the machine automatically.

To disable cooldown while keeping telemetry, set the six thresholds to zero.
Provisioned swap remains available independently of Board. No running work is
terminated by the plugin or by changing its thresholds.
