# T646 static analysis audit

The audit starts from origin/main and covers all 291 tracked Python files plus
static/board.js. Tools: Ruff 0.17.7, mypy 2.4.1, Vulture 2.16, ESLint 10.4.0,
Node 24.22.3. Ruff's S and B families provide the security and bugbear pass.

## Fixed and enforced

- Added policy_hook.py, pi_gate.py, steer_runner.py and scripts/ to the normal
  mypy gate: 97 production/helper files now pass check_untyped_defs. The initial
  expanded pass found 55 errors in five files.
- Narrowed repeated dictionary/list lookups using a single checked value, declared
  the network-path sentinel in agy_paths as list[str] | None, and typed script
  accumulators and AST statement spans. AST end_lineno may be absent.
- An additional Windows-target mypy pass found 12 platform API errors in six
  files. POSIX process/session calls now use sys.platform guards that mypy can
  narrow, and CI checks both default and win32 targets. Runtime platform choices
  remain equivalent on the supported Linux, macOS and Windows systems.
- Kept the concrete adapter classes in the runner registry's type, narrowed
  engine-specific calls, checked pipe availability, and restricted Windows API
  access to Windows. Dynamic module attributes are assigned through __dict__.
- Guarded cleared Claude model-switch state and ignored Antigravity response
  chunks with missing/non-integer step indexes. Regression tests exercise real
  adapters and show valid step zero remains accepted.
- Removed global S110/S112 exemptions. All 24 initial silent-handler findings
  were addressed: malformed JSON and expected OS failures use narrow exception
  types; other fallback paths name the failed function and exception class in
  diagnostics without exposing commands, paths or untrusted payloads. Expected
  unavailable Codex desktop discovery logs at debug level.
- Removed global E701/E702 exemptions; E702 remains scoped to legacy tests.
  The only application semicolon statement was split without reformatting files.
- Added ESLint control-flow/expression/undefined-name bug checks, locked npm
  dependencies, and npm ci / npm run lint in CI with Node 24. Two Promise delay
  executors now use block bodies rather than returning ignored timeout handles.
- Added passing focused SIM/PERF/PT checks to the recurring Ruff gate.

## Broader passes and remaining gaps

Commands used beyond the normal gate:

```sh
uvx ruff check . --extend-select SIM,PERF,PT --output-format concise
uvx ruff check . --select S110,S112 --output-format concise
uvx ruff check . --select E701,E702 --output-format concise
uvx ruff check . --select E722,F --output-format concise
uvx mypy --no-incremental --explicit-package-bases .
uvx mypy --strict --explicit-package-bases .
uvx vulture . --min-confidence 100
npm ci --ignore-scripts
npm run lint
```

- The initial SIM/PERF/PT pass produced 9,488 findings, dominated by PT009's
  preference for pytest asserts over unittest methods. Remaining suggestions
  include context managers, comprehensions, nested-condition simplification and
  assertion style. These were reviewed without bulk conversion or unsafe fixes.
- The initial all-file mypy pass produced 756 errors in 126 files; strict mode
  produced 13,346 in 256 files, largely missing annotations/generic arguments,
  untyped calls and legacy test doubles. These are audit baselines, not zero-error
  guarantees. Tests and archived experiments remain outside the recurring mypy
  file list. ignore_missing_imports remains enabled; full strict typing is still
  a follow-up. Explicit package bases avoid duplicate fake_claude module names.
- Vulture at 100% confidence reported no findings. Lower-confidence unused public
  functions and hooks were not deleted merely because a static scan cannot see
  dynamic registration.
- The forced E722/F pass found 71 import findings confined to the archived
  docs/experiments/deferred-threads harness (star imports and one unused import).
  Its existing local Ruff configuration ignores ALL; it is not application code.
  No bare-except findings were reported. The forced E701/E702 pass found 56
  initial findings, mostly the same archived harness and legacy test setup.
- Security rules still retain the existing S603/S607 exemptions for intentional
  subprocess invocation and platform executable lookup. Ruff is static analysis,
  not proof that arbitrary external tools or all data shapes are safe.
- ESLint intentionally focuses on bugs rather than formatting/unused catch
  bindings; no TypeScript conversion or complete DOM type checking was added.

## Validation

Required local checks are Ruff, mypy, node --check, isolated encoding check,
strict-policy telemetry tests, the full non-browser pytest suite and the browser
suite. The cloud's installed Chromium can run the browser suite with
BOARD_CHROMIUM=/usr/bin/chromium; Playwright's download host is blocked here.
The PR records the final outcomes and counts.
