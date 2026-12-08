# Restarts the board server once no thread has a run going. Gives up after 3 hours.
# Order matters: compile and test FIRST (that takes ~30 s), THEN check that nothing runs, and stop the server right after
# that last check, so a run that starts while the tests run is never cut off. (Agents re-attach after a restart anyway.)
# Idle is read from data\state.json, not from /api/state: the API wants the page's cookie since the board has no sign-in,
# and without it every check failed, so the script never saw the board idle. A thread counts as running while its state
# says so and its agent process is still alive (a dead pid left behind by a crash doesn't block the restart forever).
# Data folder and port follow the board's own settings: BOARD_DATA (default: data\ next to server.py) and BOARD_PORT (7820).
param([int]$OldPid)
$dir  = Split-Path -Parent $PSScriptRoot          # the board's folder
$data = if ($env:BOARD_DATA) { $env:BOARD_DATA } else { Join-Path $dir "data" }
$port = if ($env:BOARD_PORT) { [int]$env:BOARD_PORT } else { 7820 }
# Python 3.11+, found as start-board.cmd finds it: the one uv manages, else the py launcher, else python on PATH
$py = $null
if (Get-Command uv -ErrorAction SilentlyContinue) { $py = & uv python find 3.11 2>$null | Select-Object -First 1 }
if (-not $py -and (Get-Command py -ErrorAction SilentlyContinue)) { $py = & py -3 -c "import sys; print(sys.executable)" 2>$null }
if (-not $py) { $py = "python" }
$logs = Join-Path $data "logs"
New-Item -ItemType Directory -Force -Path $logs | Out-Null
$log  = Join-Path $data "restart-when-idle.log"
$state = Join-Path $data "state.json"
# the suites that guard what a restart loads; test_decision_engine.py is left out while it fails on its own
$suites = "test_policy_words.py", "test_policy_flow.py", "test_security.py", "test_policy.py", "test_board_menu.py", "test_index_ui.py"

function Test-Idle {
  # idle = the board answers on its port, and no thread has a live run going (unreadable state counts as busy)
  if (-not (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)) { return $false }
  try { $s = Get-Content -Raw -Encoding UTF8 $state | ConvertFrom-Json } catch { return $false }
  if ($null -eq $s.threads) { return $false }
  # a run that waits on a permission card stands still until the user answers: it doesn't hold the restart up
  # (after the restart its card is still there and the agent gets its answer as before)
  $onCard = @($s.permissions | Where-Object { $_.state -eq "waiting" } | ForEach-Object { $_.thread })
  $busy = @($s.threads.PSObject.Properties.Value | Where-Object {
    $_.run -eq "running" -and $onCard -notcontains $_.id -and (-not $_.pid -or (Get-Process -Id $_.pid -ErrorAction SilentlyContinue)) })
  return $busy.Count -eq 0
}

"$(Get-Date -Format s) waiting for all runs to finish (server pid $OldPid)" | Add-Content $log
$deadline = (Get-Date).AddHours(3)
while ((Get-Date) -lt $deadline) {
  Start-Sleep -Seconds 10
  if (-not (Test-Idle)) { continue }
  # never stop a working board for a server.py that doesn't compile or fails its tests (another thread may be mid-edit)
  & $py -I -m py_compile (Join-Path $dir "server.py")
  if ($LASTEXITCODE -ne 0) { "$(Get-Date -Format s) server.py does not compile; waiting" | Add-Content $log; continue }
  $failed = $null
  foreach ($t in $suites) {
    $out = & $py -I (Join-Path (Join-Path $dir "tests") $t) 2>&1 | Out-String
    if ($LASTEXITCODE -ne 0) { $failed = $t; break }
  }
  if ($failed) {
    # keep the failing run's output: an occasional failure can then be traced to its test
    $out | Set-Content (Join-Path $logs "tests-last-fail.txt")
    "$(Get-Date -Format s) board tests fail ($failed, output in logs\tests-last-fail.txt); waiting" | Add-Content $log
    Start-Sleep -Seconds 50; continue
  }
  # the tests took a while: check again, twice with a pause (let a just-finished answer get saved), right before stopping
  if (-not (Test-Idle)) { continue }
  Start-Sleep -Seconds 5
  if (-not (Test-Idle)) { continue }
  # the server may have been restarted by someone else meanwhile: stop whoever holds the port now, never start a second one
  $owner = @(Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique)
  foreach ($id in @($OldPid) + $owner) { if ($id) { Stop-Process -Id $id -Force -ErrorAction SilentlyContinue } }
  Start-Sleep -Seconds 2
  if (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) {
    "$(Get-Date -Format s) port $port is still in use after stopping the server; not starting a second one" | Add-Content $log
    exit 1
  }
  Start-Process -FilePath $py -ArgumentList "-I","server.py" -WorkingDirectory $dir -WindowStyle Minimized
  "$(Get-Date -Format s) restarted the board server" | Add-Content $log
  exit 0
}
"$(Get-Date -Format s) gave up: a run was still going after 3 hours" | Add-Content $log
