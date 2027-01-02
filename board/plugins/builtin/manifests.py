"""Static manifests of Board's built-in plugins.

The lazy registry (``board.plugins.registry``) lists, toggles and schedules a built-in plugin from its manifest alone;
the plugin's own module (and everything it imports: storage scanners, the morning report, ...) is imported the first time
the plugin is started, viewed, ticked or asked for an action. The plugin classes read their manifest from here, so the
two never drift apart.
"""
from __future__ import annotations

from ..host import PluginManifest

AGENT_RUNTIME = PluginManifest(
    id="agent_runtime", name="Agent runtime", version="1.0.0",
    description="Local agent drivers and their runtime capabilities",
    default_enabled=True, capabilities=("agent_runtime",), tier="core", source="builtin",
)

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

STATS = PluginManifest(
    id="stats",
    name="Stats",
    version="1.0.0",
    description="Stats metrics and scorecard service with the Morning Report tab; loads only when used",
    default_enabled=True,
    tick_interval_s=3600.0,
    capabilities=("stats_metrics", "scorecard", "morning_report_tab"),
    source="builtin",
    tier="core",
    ui_slots=("tab:morning-report",),
)

FLEET = PluginManifest(
    id="fleet",
    name="Fleet",
    version="1.0.0",
    description="Federation of boards and VPS fleet provisioning, loaded only when federation or autoscale is on",
    default_enabled=True,
    tick_interval_s=60.0,
    capabilities=("federation", "fleet_provisioning"),
    source="builtin",
)

ORCHESTRATION_MODULES = ("orch", "multi_orch", "rounds", "decisions")
ORCHESTRATION = PluginManifest(
    id="orchestration",
    name="Orchestration",
    version="1.0.0",
    description="ORCH, scoped orchestrators, review rounds and run decisions as one core boundary",
    default_enabled=True,
    tick_interval_s=3600.0,
    capabilities=("orchestration", *ORCHESTRATION_MODULES),
    source="builtin",
    tier="core",
)

HISTORY = PluginManifest(
    id="history",
    name="History",
    version="1.0.0",
    description="Conversation history queries, lazy conversation links, the index.md context layer and compaction triggers",
    default_enabled=True,
    tick_interval_s=3600.0,
    capabilities=("conversation_history", "context_index", "compaction"),
    source="builtin",
    tier="core",
    on_demand=True,
)

EXPERIMENTS = PluginManifest(
    id="experiments",
    name="Experiments",
    version="1.0.0",
    description="Operational experimentation: hypotheses, model/task setups, trajectories and comparison metrics",
    default_enabled=False,
    tick_interval_s=3600.0,
    capabilities=("experiments.hypotheses", "experiments.setups", "experiments.trajectories", "experiments.compare"),
    source="builtin",
)

ORCHESTRATION = PluginManifest(
    id="orchestration",
    name="Orchestration",
    version="1.0.0",
    description="Orchestrator turns, review rounds, decision reconciliation and Supervisor channels.",
    default_enabled=True,
    tier="core",
    capabilities=("turns", "reviews", "reconciliation", "supervisor"),
)


# id -> (manifest, "module:attr" relative to board.plugins): the registry's lazy import targets.
BUILTIN_SPECS: dict[str, tuple[PluginManifest, str]] = {
    AGENT_RUNTIME.id: (AGENT_RUNTIME, "builtin.agent_runtime_plugin:AgentRuntimePlugin"),
    STORAGE_MANAGER.id: (STORAGE_MANAGER, "builtin.storage_manager:StorageManagerPlugin"),
    MORNING_PR_REPORT.id: (MORNING_PR_REPORT, "builtin.morning_report:MorningReportPlugin"),
    ORCHESTRATION.id: (ORCHESTRATION, "core.orchestration.plugin:OrchestrationPlugin"),
    STATS.id: (STATS, "builtin.stats:StatsPlugin"),
    FLEET.id: (FLEET, "builtin.fleet:FleetPlugin"),
    HISTORY.id: (HISTORY, "builtin.history:HistoryPlugin"),
    EXPERIMENTS.id: (EXPERIMENTS, "builtin.experiments:ExperimentsPlugin"),
}


# Self-describing operation specs (``describe()``), read by the dynamic CLI (board/plugins/cli.py) without importing
# the plugin: the CLI builds its subcommands from these and loads the plugin only to run one.
_PRESSURE = {"name": "pressure", "type": "str", "choices": ["ok", "warn", "critical"],
             "help": "pretend this disk pressure (testing the guards)"}
_CATEGORIES = {"name": "categories", "type": "list", "help": "storage categories to include (default: all)"}

STORAGE_MANAGER_SPEC: dict[str, object] = {
    "name": STORAGE_MANAGER.id,
    "summary": STORAGE_MANAGER.description,
    "operations": [
        {"name": "sample", "summary": "take one free-space sample now", "readOnly": False, "params": []},
        {"name": "inventory", "summary": "what takes disk space, by category", "readOnly": True,
         "params": [_CATEGORIES, _PRESSURE]},
        {"name": "cleanup", "summary": "prune safe-to-delete storage (dry run unless --no-dry-run)", "readOnly": False,
         "params": [{"name": "dry_run", "type": "bool", "default": True, "help": "only list what would go"},
                    _CATEGORIES, _PRESSURE]},
        {"name": "housekeeping_view", "summary": "the housekeeping jobs and their last runs", "readOnly": True,
         "params": []},
        {"name": "housekeeping_run", "summary": "run one housekeeping job (dry run unless --no-dry)", "readOnly": False,
         "params": [{"name": "job", "type": "str", "required": True, "help": "the job's name"},
                    {"name": "dry", "type": "bool", "default": True, "help": "only list what it would do"}]},
    ],
}

MORNING_PR_REPORT_SPEC: dict[str, object] = {
    "name": MORNING_PR_REPORT.id,
    "summary": MORNING_PR_REPORT.description,
    "operations": [
        {"name": "generate", "summary": "make the morning PR report now", "readOnly": False,
         "params": [{"name": "repos", "type": "list", "help": "owner/name repositories (default: the board's)"},
                    {"name": "window_hours", "type": "float", "help": "look back this many hours (1..744)"},
                    {"name": "include_github", "type": "bool", "help": "ask GitHub for PR states"},
                    {"name": "tag", "type": "str", "help": "only this project tag"}]},
        {"name": "latest", "summary": "the latest report", "readOnly": True,
         "params": [{"name": "tag", "type": "str", "help": "only this project tag"},
                    {"name": "refresh", "type": "bool", "default": False, "help": "refresh live states first"}]},
        {"name": "action", "summary": "act on one report item (merge, retry, close, snooze)", "readOnly": False,
         "params": [{"name": "item_id", "type": "str", "required": True, "help": "the report item"},
                    {"name": "action", "type": "str", "required": True,
                     "choices": ["merge", "retry", "close", "snooze"], "help": "what to do"}]},
    ],
}

STATS_SPEC: dict[str, object] = {
    "name": STATS.id,
    "summary": STATS.description,
    "operations": [
        {"name": "metrics", "summary": "read the latest stats snapshot", "readOnly": True,
         "params": [{"name": "period", "type": "str", "choices": ["day", "week", "month"]}]},
        {"name": "morning_report_tab", "summary": "read the saved report with metrics", "readOnly": True,
         "params": [{"name": "tag", "type": "str"}, {"name": "period", "type": "str", "choices": ["day", "week", "month"]}]},
    ],
}

FLEET_SPEC: dict[str, object] = {
    "name": FLEET.id,
    "summary": FLEET.description,
    "operations": [
        {"name": "status", "summary": "what of the fleet runs now (loads nothing)", "readOnly": True, "params": []},
        {"name": "restart_federation", "summary": "apply a changed federation.mode now", "readOnly": False,
         "params": []},
        {"name": "nodes", "summary": "the federated boards this master sees", "readOnly": True, "params": []},
    ],
}

ORCHESTRATION_SPEC: dict[str, object] = {
    "name": ORCHESTRATION.id,
    "summary": ORCHESTRATION.description,
    "operations": [
        {"name": "status", "summary": "orchestrators, review rounds, deciding threads and watch health", "readOnly": True,
         "params": []},
        {"name": "orchestrators", "summary": "the active orchestrators (as GET /api/orchestrators)", "readOnly": True,
         "params": []},
        {"name": "rounds", "summary": "ORCH's review-round settings and last result", "readOnly": True, "params": []},
    ],
}

AGENT_RUNTIME_SPEC: dict[str, object] = {
    "name": AGENT_RUNTIME.id,
    "summary": AGENT_RUNTIME.description,
    "operations": [
        {"name": "status", "summary": "list registered work engines", "readOnly": True, "params": []},
    ],
}

HISTORY_SPEC: dict[str, object] = {
    "name": HISTORY.id,
    "summary": HISTORY.description,
    "operations": [
        {"name": "conversation", "summary": "one page of a conversation, newest first, credentials scrubbed", "readOnly": True,
         "params": [{"name": "id", "type": "str", "required": True, "help": "thread id, display id, session id or orch id"},
                    {"name": "turn", "type": "str", "help": "centre the page on this turn"},
                    {"name": "limit", "type": "int", "help": "messages per page (1..50)"},
                    {"name": "before", "type": "str", "help": "cursor from a previous page"}]},
        {"name": "link", "summary": "the prompt line naming a thread's origin conversation", "readOnly": True,
         "params": [{"name": "thread", "type": "str", "required": True, "help": "the thread"}]},
        {"name": "index", "summary": "the index.md context layer, whole or one section", "readOnly": True,
         "params": [{"name": "section", "type": "str", "help": "heading or slug"}]},
        {"name": "index-line", "summary": "the prompt line that points a thread at the index", "readOnly": True,
         "params": [{"name": "thread", "type": "str", "required": True, "help": "the thread"}]},
        {"name": "compaction", "summary": "would a boundary or pre-idle compaction fire for a thread, and why",
         "readOnly": True,
         "params": [{"name": "thread", "type": "str", "required": True, "help": "the thread"},
                    {"name": "has_queued", "type": "bool", "default": False, "help": "a follow-up is queued"},
                    {"name": "busy", "type": "bool", "default": False, "help": "the thread is busy"}]},
    ],
}

_HYPOTHESIS = {"name": "hypothesis", "type": "str", "required": True, "help": "the hypothesis id"}

EXPERIMENTS_SPEC: dict[str, object] = {
    "name": EXPERIMENTS.id,
    "summary": EXPERIMENTS.description,
    "operations": [
        {"name": "hypothesis_add", "summary": "record a new hypothesis", "readOnly": False,
         "params": [{"name": "id", "type": "str", "required": True, "help": "the hypothesis id"},
                    {"name": "statement", "type": "str", "required": True, "help": "what is expected"},
                    {"name": "metric", "type": "str", "help": "the metric that decides it"}]},
        {"name": "hypothesis_update", "summary": "change a hypothesis' status or notes", "readOnly": False,
         "params": [{"name": "id", "type": "str", "required": True, "help": "the hypothesis id"},
                    {"name": "status", "type": "str", "choices": ["open", "supported", "refuted", "inconclusive"]},
                    {"name": "notes", "type": "str"}]},
        {"name": "hypotheses", "summary": "list hypotheses", "readOnly": True,
         "params": [{"name": "status", "type": "str", "help": "only this status"}]},
        {"name": "setups", "summary": "list model/task setups", "readOnly": True,
         "params": [{"name": "kind", "type": "str", "help": "only this kind"}]},
        {"name": "trajectories", "summary": "list recorded trajectories", "readOnly": True,
         "params": [{"name": "hypothesis", "type": "str", "help": "only this hypothesis"},
                    {"name": "limit", "type": "int", "help": "at most this many"}]},
        {"name": "compare", "summary": "comparison metrics of a hypothesis' arms", "readOnly": True,
         "params": [_HYPOTHESIS, {"name": "baseline", "type": "str", "help": "the baseline arm"}]},
    ],
}

BUILTIN_DESCRIBE: dict[str, dict[str, object]] = {
    AGENT_RUNTIME.id: AGENT_RUNTIME_SPEC,
    STORAGE_MANAGER.id: STORAGE_MANAGER_SPEC,
    MORNING_PR_REPORT.id: MORNING_PR_REPORT_SPEC,
    FLEET.id: FLEET_SPEC,
    ORCHESTRATION.id: {
        "name": ORCHESTRATION.id,
        "summary": ORCHESTRATION.description,
        "operations": [{"name": "status", "summary": "show orchestration watch health", "readOnly": True, "params": []}],
    },
    STATS.id: STATS_SPEC,
    HISTORY.id: HISTORY_SPEC,
    EXPERIMENTS.id: EXPERIMENTS_SPEC,
}
