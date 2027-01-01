"""Static manifests of Board's built-in plugins.

The lazy registry (``board.plugins.registry``) lists, toggles and schedules a built-in plugin from its manifest alone;
the plugin's own module (and everything it imports: storage scanners, the morning report, ...) is imported the first time
the plugin is started, viewed, ticked or asked for an action. The plugin classes read their manifest from here, so the
two never drift apart.
"""
from __future__ import annotations

from ..host import PluginManifest

STORAGE_MANAGER = PluginManifest(
    id="storage-manager",
    name="Storage Manager",
    version="0.1.0",
    description=(
        "Watches free-space trends (growth over size), runs bounded disk-pressure guards, and exposes "
        "safe storage cleanup and housekeeping jobs through one card."
    ),
    default_enabled=False,
    tick_interval_s=60.0,
    capabilities=("storage", "growth-watch", "housekeeping", "cards", "events"),
    source="builtin",
)

MORNING_PR_REPORT = PluginManifest(
    id="morning-pr-report",
    name="Morning PR Report",
    version="1.0.0",
    description="Daily morning PR management report with project-tag grouping and quick decision actions",
    default_enabled=True,
    tick_interval_s=300.0,
    capabilities=("morning_report", "pr_management"),
    source="builtin",
)

# id -> (manifest, "module:attr" relative to board.plugins.builtin): the registry's lazy import targets.
BUILTIN_SPECS: dict[str, tuple[PluginManifest, str]] = {
    STORAGE_MANAGER.id: (STORAGE_MANAGER, "storage_manager:StorageManagerPlugin"),
    MORNING_PR_REPORT.id: (MORNING_PR_REPORT, "morning_report:MorningReportPlugin"),
}
