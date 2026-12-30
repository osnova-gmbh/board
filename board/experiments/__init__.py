"""Board Experiment Engine v1: specs, budgets, Turn-1 preflight gate, fleet launcher and runner."""
from .budget import (
    BudgetCaps,
    BudgetSnapshot,
    check_budget,
    check_stop_rules,
    collect_spend_from_usage,
    count_gh_calls,
)
from .preflight import (
    PreflightAbortController,
    Turn1Expectation,
    Turn1Receipt,
    expectation_for_arm,
    verify_turn1_events,
    verify_worktree,
)
from .runner import collect_compaction_summary
from .spec import (
    VERDICTS,
    ExperimentSpec,
    ResultRecord,
    SpecError,
    append_event,
    load_spec,
    parse_yaml_or_json,
    validate_spec,
    write_result,
)

__all__ = [
    "VERDICTS",
    "BudgetCaps",
    "BudgetSnapshot",
    "ExperimentSpec",
    "PreflightAbortController",
    "ResultRecord",
    "SpecError",
    "Turn1Expectation",
    "Turn1Receipt",
    "append_event",
    "check_budget",
    "check_stop_rules",
    "collect_compaction_summary",
    "collect_spend_from_usage",
    "count_gh_calls",
    "expectation_for_arm",
    "load_spec",
    "parse_yaml_or_json",
    "validate_spec",
    "verify_turn1_events",
    "verify_worktree",
    "write_result",
]
