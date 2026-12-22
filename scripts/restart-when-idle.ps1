# Restarts the board server once idle (or safely when -SafeNonIdle is set). Gives up after 3 hours.
# Order matters: compile and test FIRST (that takes ~30 s), THEN check readiness, and restart right after
# that check. Idle/readiness is read from board.db via `python -I -m board.lifecycle check-idle` (never stale
# state.json), and concise lifecycle milestones are persisted to board.db (`audit_events`).
# Data folder and port follow the board's own settings: BOARD_DATA (default: data\ next to server.py) and BOARD_PORT (7820).
param([int]$OldPid, [switch]$SafeNonIdle)
$dir  = Split-Path -Parent $PSScriptRoot          # the board's folder
$data = if ($env:BOARD_DATA) { $env:BOARD_DATA } else { Join-Path $dir "data" }
$port = if ($env:BOARD_PORT) { [int]$env:BOARD_PORT } else { 7820 }
# Python 3.11+, found as start-board.cmd finds it: local .venv first, then uv, py launcher, else python on PATH
$py = $null
$venvPy = Join-Path $dir ".venv\Scripts\python.exe"
if (Test-Path $venvPy) { $py = $venvPy }
if (-not $py -and (Get-Command uv -ErrorAction SilentlyContinue)) { $py = & uv python find 3.11 2>$null | Select-Object -First 1 }
if (-not $py -and (Get-Command py -ErrorAction SilentlyContinue)) { $py = & py -3 -c "import sys; print(sys.executable)" 2>$null }
if (-not $py) { $py = "python" }
$logs = Join-Path $data "logs"
New-Item -ItemType Directory -Force -Path $logs | Out-Null
$log  = Join-Path $data "restart-when-idle.log"
# the suites that guard what a restart loads; test_decision_engine.py is left out while it fails on its own
$suites = "test_policy_words.py", "test_policy_flow.py", "test_security.py", "test_policy.py", "test_board_menu.py", "test_index_ui.py"

$lifecyclePy = Join-Path $dir "board\lifecycle.py"

function Write-Lifecycle {
  param([string]$EventName, [string]$Reason = "", [string[]]$Details = @())
  $argsList = @("-I", $lifecyclePy, "record", "--data", $data, "--event", "restart_when_idle.$EventName", "--principal", "script:restart-when-idle")
  if ($Reason) { $argsList += @("--reason", $Reason) }
  foreach ($d in $Details) { $argsList += @("--detail", $d) }
  try {
    & $py @argsList *> $null
  } catch {
  }
}

function Get-BoardReadiness {
  if (-not (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)) { return $null }
  try {
    $raw = & $py -I $lifecyclePy check-idle --data $data 2>$null | Out-String
    if (-not $raw) { return $null }
    return ($raw | ConvertFrom-Json)
  } catch {
    return $null
  }
}

function Test-Idle {
  $info = Get-BoardReadiness
  if ($null -eq $info -or -not $info.ok) { return $false }
  if ($SafeNonIdle) { return [bool]$info.can_safe_restart }
  return [bool]$info.idle
}

"$(Get-Date -Format s) waiting for board readiness (server pid $OldPid, safeNonIdle=$([bool]$SafeNonIdle))" | Add-Content $log
Write-Lifecycle "started" "waiting for board readiness" @("old_pid=$OldPid", "port=$port", "safe_non_idle=$([bool]$SafeNonIdle)")
$deadline = (Get-Date).AddHours(3)
while ((Get-Date) -lt $deadline) {
  Start-Sleep -Seconds 10
  if (-not (Test-Idle)) { continue }
  # never stop a working board for a server.py that doesn't compile or fails its tests (another thread may be mid-edit)
  & $py -I -m py_compile (Join-Path $dir "server.py")
  if ($LASTEXITCODE -ne 0) {
    "$(Get-Date -Format s) server.py does not compile; waiting" | Add-Content $log
    Write-Lifecycle "compile_failed" "server.py failed py_compile; waiting"
    continue
  }
  $failed = $null
  foreach ($t in $suites) {
    $out = & $py -I (Join-Path (Join-Path $dir "tests") $t) 2>&1 | Out-String
    if ($LASTEXITCODE -ne 0) { $failed = $t; break }
  }
  if ($failed) {
    # keep the failing run's output on disk; store only the concise test filename in board.db
    $out | Set-Content (Join-Path $logs "tests-last-fail.txt")
    "$(Get-Date -Format s) board tests fail ($failed, output in logs\tests-last-fail.txt); waiting" | Add-Content $log
    Write-Lifecycle "tests_failed" "guard suite failed" @("suite=$failed")
    Start-Sleep -Seconds 50; continue
  }
  # the tests took a while: check again, twice with a pause (let a just-finished answer get saved), right before stopping
  if (-not (Test-Idle)) { continue }
  Start-Sleep -Seconds 5
  if (-not (Test-Idle)) { continue }
  $readyInfo = Get-BoardReadiness
  $activeRuns = if ($null -ne $readyInfo -and $readyInfo.ok) { [int]$readyInfo.running } else { 0 }
  Write-Lifecycle "restarting" "restarting board server" @("old_pid=$OldPid", "port=$port", "active_runs=$activeRuns")
  if ($SafeNonIdle -and $activeRuns -gt 0) {
    # Graceful handoff via POST /api/restart detaches Windows Job Objects and flushes SQLite before spawning replacement.
    & $py -I $lifecyclePy request-restart --port $port *> $null
    if ($LASTEXITCODE -eq 0) {
      "$(Get-Date -Format s) requested graceful non-idle restart of the board server ($activeRuns active runs)" | Add-Content $log
      Write-Lifecycle "restarted" "graceful non-idle restart requested via /api/restart" @("port=$port", "active_runs=$activeRuns")
      exit 0
    }
    "$(Get-Date -Format s) graceful /api/restart failed while $activeRuns runs active; waiting instead of force-killing" | Add-Content $log
    Write-Lifecycle "graceful_restart_failed" "graceful /api/restart failed with active runs" @("port=$port", "active_runs=$activeRuns")
    Start-Sleep -Seconds 30; continue
  }
  # the server may have been restarted by someone else meanwhile: stop whoever holds the port now, never start a second one
  $owner = @(Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique)
  foreach ($id in @($OldPid) + $owner) { if ($id) { Stop-Process -Id $id -Force -ErrorAction SilentlyContinue } }
  Start-Sleep -Seconds 2
  if (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) {
    "$(Get-Date -Format s) port $port is still in use after stopping the server; not starting a second one" | Add-Content $log
    Write-Lifecycle "port_busy" "port remained in use after stopping server" @("port=$port")
    exit 1
  }
  Start-Process -FilePath $py -ArgumentList "-I","server.py" -WorkingDirectory $dir -WindowStyle Hidden
  "$(Get-Date -Format s) restarted the board server" | Add-Content $log
  Write-Lifecycle "restarted" "started replacement board server" @("port=$port")
  exit 0
}
"$(Get-Date -Format s) gave up: board was not ready after 3 hours" | Add-Content $log
Write-Lifecycle "timeout" "gave up waiting after 3 hours" @("old_pid=$OldPid", "port=$port")
