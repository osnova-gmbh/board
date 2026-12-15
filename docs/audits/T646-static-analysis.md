# T646 static analysis audit

The initial audit started from origin/main and scanned all 291 then-tracked
Python files plus static/board.js. Its broad-scan snapshots are revision-qualified
below. After synchronizing upstream main 41de9fe for the security follow-up, the
repository has 303 tracked Python files; the recurring mypy gate checks 98 files. Tools: Ruff 0.17.7, mypy 2.4.1, Vulture 2.16, ESLint 10.17.0,
Node 24.22.3. Ruff's S and B families provide the security and bugbear pass.

## Fixed and enforced

- Added policy_hook.py, pi_gate.py, steer_runner.py and scripts/ to the normal
  mypy gate: the initial expansion checked 97 production/helper files with
  check_untyped_defs and found 55 errors in five files. After the later upstream
  synchronization, all 98 files in the recurring gate pass.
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
- Guarded cleared Claude model-switch state. Antigravity response chunks retain
  string step ids and normalize numeric string/integer ids to the same buffer.
  Missing or malformed ids use a fallback buffer instead of dropping answer text;
  successful results without a full response flush any pending text. Regression
  tests exercise emitted answers and turn completion through the real adapters.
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
- Broad mypy scans report missing annotations/generic arguments, untyped calls
  and legacy test doubles. Tests and archived experiments remain outside the
  recurring file list; ignore_missing_imports remains enabled. Full strict typing
  is outside this task's completion criteria. Explicit package bases avoid
  duplicate fake_claude module names.
- Reproduction snapshot: checked-out commit
  3f52bc808409967abb070b302566264a039c13c4, Linux, Python 3.12.14,
  mypy 2.4.1, with the cloud's existing import/type environment. Running the two
  mypy commands above with `uvx --from mypy==2.4.1 mypy` and `--no-incremental`
  produced 757 errors in 126 files (normal) and 13,355 in 256 files (strict), each
  checking 291 source files. These replace the earlier unpinned implementation
  counts (756/126 and 13,346/256), which were not final-head reproduction results.
  The independent review observed 752/125 and 13,356/256. Counts depend on source
  revision and available imported typing information; none of these snapshots
  claims a portable remaining-error total or a zero-error broad/strict gate.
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

## Independent review corrections

- Expected SSE connection/timeout failures log at debug level; unexpected stream
  failures still log a warning, and both paths unsubscribe the listener. HTTP
  regression cases inject only socket-write failures after real response headers.
- No uat-artifacts files are tracked in the final tree. They were briefly added
  during implementation and removed by 9b6e9b9; .gitignore excludes regenerated
  local output. Old screenshots in commit history are not final-head evidence.
  Browser verification is rerun for the review fixes; the PR records its result.
- No prompt files or live ownership metadata changed. The prior ownership refusal
  is preserved; this audit's deliverables end at the pushed branch and open PR.

## Independent security review disposition

- npm audit confirmed two moderate vulnerable package entries (eslint and its
  minimatch dependency), including two minimatch advisories. ESLint is updated
  from 10.4.0 to 10.17.0; the lock now resolves minimatch 11.0.13. npm audit after
  installation reports zero vulnerabilities. These are development tools, not
  application runtime dependencies; npm lint is checked with the updated lock.
- The Pydantic-typed-code claim does not apply to this repository snapshot:
  tracked source and configuration contain no pydantic, BaseModel or
  model_validator references, and the sole declared Python runtime dependency is
  Windows-only pywinpty. A supplemental mypy run with Pydantic available checks
  both targets as well. CI is not given an unused dependency on this basis;
  ignore_missing_imports and its documented general limitations are unchanged.
- HookGuard is constructed only inside `if engine == "antigravity"`. The watch
  thread starts only when that guard exists, so its adapter is AgyAdapter; the
  isinstance narrowing preserves the existing reachable hook-change notice.
  Claude/Pi do not enter this guard path and did not lose a notice through this
  narrowing. Rechecking real Antigravity tampering did expose a different race:
  killing the child can finish the reader before the watcher prints its notice,
  allowing runner exit to lose the notice or emit it after board.finished.
  A deterministic delayed-notice regression failed before the fix. The watcher
  now publishes its changed flag before killing, and the runner waits for its
  notice and reader output before the terminal event. No new guard policy is
  added for other engines.
- The read-only artifact diff succeeded without user intervention. No
  uat-artifacts files are tracked or added by this branch; historical screenshots
  remain excluded from final-head evidence.
- The reviewer reports four local Windows browser-profile cleanup failures. The
  tracked browser fixture and implicated browser tests match the base, and the
  previous Windows CI job passed (run 49630748071). This Linux cloud cannot
  reproduce those local Windows failures; their cleanup flakiness is outside the
  audit/development-dependency fixes. No failures are hidden or newly skipped.

## Upstream synchronization during security verification

The PR could not start a new CI run because upstream main had advanced and the
feature branch conflicted. Main 41de9fe was merged into the feature branch only;
no PR merge or push to main was performed. Conflict resolution retains upstream
UI-path filtering, settings/restart/ownership verification functionality, and this
audit's Node/ESLint gate, exception diagnostics and explicit platform checks.
Original broad mypy snapshots still refer to 3f52bc8, not the newer 303-file tree.
Runs started before the tree update are superseded; the PR records verification
rerun after conflict resolution. Windows-only local profile cleanup remains a
reported outside-scope limitation; live PC state is not tested from this cloud.

The upstream workflow-filter regression initially parsed shell by splitting at
`- run:`, accidentally including the new Node setup action in the shell text.
It now reads the actual `paths` step using the already-required PyYAML dependency
and still executes that shell against real temporary Git repositories for all
path cases. New upstream browser cases record video: this cloud uses its installed
Chromium and system FFmpeg, and invokes pytest as `python -m pytest` like CI so
the project imports resolve correctly. No video or test assertions are disabled.
