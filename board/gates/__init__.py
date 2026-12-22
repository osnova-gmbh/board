"""The board's check of every tool call, run from the runtime copy the board makes at its start (agents.runtime):
policy_hook.py (Claude), pi_gate.py and pi_gate.ts (Pi, Antigravity, Codex) and the permission bridge perm_mcp.py.
They load each other and board/policy.py by path, never through this package."""
