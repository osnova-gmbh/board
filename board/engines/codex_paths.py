"""Locate complete Windows Codex installations without changing the user's PATH or settings.

The implementation lives in agent_engines.codex_paths (osnova-gmbh/agent-engines, docs/engines.md section 9): this
module re-exports it, so board modules keep importing board.engines.codex_paths and get the very same objects."""
from agent_engines.codex_paths import (
    WINDOWS_HELPERS as WINDOWS_HELPERS,
    WINDOWS_MAX_PATH as WINDOWS_MAX_PATH,
    helpers_launchable as helpers_launchable,
    resolve_executable as resolve_executable,
    standalone_exe as standalone_exe,
)
