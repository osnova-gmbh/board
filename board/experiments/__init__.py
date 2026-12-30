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
    verify_turn1_events,
    verify_worktree,
)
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
    "collect_spend_from_usage",
    "count_gh_calls",
    "load_spec",
    "parse_yaml_or_json",
    "validate_spec",
    "verify_turn1_events",
    "verify_worktree",
    "write_result",
]
