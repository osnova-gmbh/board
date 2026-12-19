# Safely updates this checkout from its upstream branch and restarts the board (Windows).
#   update-board.ps1 [-NonInteractive] [-Check] [-WaitTimeoutSeconds N]
# BOARD_PORT (7820) and BOARD_DATA (.\data) work as for start-board.cmd. The branch is the checkout's own upstream (main or staging).
# Steps: refuse a dirty tree, wait until no thread has a live run (read from BOARD_DATA\board.db), fetch, fast-forward only,
# py_compile + node --check, restart gracefully (the board saves its state itself), wait for /api/health, confirm the threads that were active are still there.
# -Check changes nothing. Without -NonInteractive it pauses before closing, so a double-click window stays readable.
param([switch]$NonInteractive, [switch]$Check, [int]$WaitTimeoutSeconds = $(if ($env:BOARD_UPDATE_WAIT) { [int]$env:BOARD_UPDATE_WAIT } else { 10800 }))
$ErrorActionPreference = "Continue"
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $dir
$port = if ($env:BOARD_PORT) { [int]$env:BOARD_PORT } else { 7820 }
$data = if ($env:BOARD_DATA) { $env:BOARD_DATA } else { Join-Path $dir "data" }
$env:BOARD_DATA = $data

function Finish([int]$code) {
  if (-not $NonInteractive -and [Environment]::UserInteractive) { try { [void](Read-Host "Press Enter to close") } catch {} }
  exit $code
}
function Say($m) { Write-Host "update-board: $m" }
function Fail($m) { [Console]::Error.WriteLine("update-board: $m"); Finish 1 }

# Python 3.11+, found as start-board.cmd finds it
$py = $null
if (Test-Path (Join-Path $dir ".venv\Scripts\python.exe")) { $py = Join-Path $dir ".venv\Scripts\python.exe" }
if (-not $py -and (Get-Command uv -ErrorAction SilentlyContinue)) { $py = & uv python find 3.11 2>$null | Select-Object -First 1 }
if (-not $py -and (Get-Command py -ErrorAction SilentlyContinue)) { $py = & py -3 -c "import sys; print(sys.executable)" 2>$null }
if (-not $py) { $py = "python" }
if (-not (Get-Command git -ErrorAction SilentlyContinue)) { Fail "git is not installed" }

function Get-Health {
  try { $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 3 "http://127.0.0.1:$port/api/health"; if ($r.StatusCode -eq 200) { return ($r.Content | ConvertFrom-Json) } } catch {}
  return $null
}
function Get-Active {   # Ok = $false when board.db is unreadable; Ids = thread codes with a live run (possibly none)
  $out = & $py -I (Join-Path $dir "scripts\running_threads.py") --data $data 2>$null
  if ($LASTEXITCODE -ne 0) { return [pscustomobject]@{ Ok = $false; Ids = @() } }
  return [pscustomobject]@{ Ok = $true; Ids = @($out | Where-Object { $_ }) }
}
function Request-Restart {   # the board's own restart: it saves its state, starts the new process, agents re-attach
  try {
    $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 10 -Method Post -Uri "http://127.0.0.1:$port/api/restart" -ContentType "application/json" -Body "{}" -Headers @{ Origin = "http://127.0.0.1:$port" }
    return $r.StatusCode -eq 200
  } catch { return $false }
}
function Start-Board {   # start-board.cmd clears the CODEX_* variables of an agent's shell, as for any other start
  New-Item -ItemType Directory -Force -Path (Join-Path $data "logs") | Out-Null
  $env:BOARD_NO_BROWSER = "1"
  Start-Process -FilePath "cmd.exe" -ArgumentList "/c", "start-board.cmd" -WorkingDirectory $dir -WindowStyle Hidden
}
function Short($s) { $s.Substring(0, 7) }

# 1. the checkout
if (git status --porcelain --untracked-files=no) { Fail "the working tree has uncommitted changes; commit or stash them first" }
$upstream = (git rev-parse --abbrev-ref --symbolic-full-name "@{u}" 2>$null)
if ($LASTEXITCODE -ne 0 -or -not $upstream) { Fail "this branch has no upstream" }
$branch = git rev-parse --abbrev-ref HEAD
Say "branch $branch, upstream $upstream, port $port, data $data"
git fetch --quiet ($upstream.Split("/")[0])
if ($LASTEXITCODE -ne 0) { Fail "git fetch failed" }
$old = git rev-parse HEAD; $new = git rev-parse "@{u}"
git merge-base --is-ancestor $old $new
if ($LASTEXITCODE -ne 0) { Fail "cannot fast-forward $branch to $upstream (local commits or diverged history)" }
if ($old -eq $new) { Say "already up to date at $(Short $old)" } else { Say "update waiting: $(Short $old) -> $(Short $new)" }

# 2. what is running
$up = [bool](Get-Health)
$act = Get-Active
if (-not $act.Ok -and $up) { Fail "the board is running but $data\board.db is unreadable; not touching it" }
$ids = @($act.Ids)
Say ("board " + $(if ($up) { "running" } else { "stopped" }) + "; active threads: " + $(if ($ids.Count) { $ids -join "," } else { "none" }))
if ($Check) { Say "check only: nothing changed"; Finish 0 }

# 3. wait for quiet
$deadline = (Get-Date).AddSeconds($WaitTimeoutSeconds)
while ($up -and $ids.Count -gt 0) {
  if ((Get-Date) -ge $deadline) { Fail "runs still going after ${WaitTimeoutSeconds}s: $($ids -join ',')" }
  Say "waiting for runs to finish: $($ids -join ',')"
  Start-Sleep -Seconds 10
  $act = Get-Active
  if (-not $act.Ok) { Fail "board.db became unreadable" }
  $ids = @($act.Ids)
}
$before = @($ids)

# 4. fast-forward, validate, roll back if broken
if ($old -ne $new) {
  git merge --ff-only --quiet "@{u}"
  if ($LASTEXITCODE -ne 0) { Fail "fast-forward failed" }
  $bad = $null
  & $py -I -m compileall -q -x "(tests|node_modules|\.git)" server.py board *> $null
  if ($LASTEXITCODE -ne 0) { $bad = "python files do not compile" }
  if (-not $bad) {
    if (Get-Command node -ErrorAction SilentlyContinue) { & node --check static/board.js *> $null; if ($LASTEXITCODE -ne 0) { $bad = "static/board.js fails node --check" } }
    else { Say "node not found: skipping the board.js syntax check" }
  }
  if ($bad) { git reset --keep $old *> $null; Fail "$bad in $(Short $new); rolled back to $(Short $old), board left as it was" }
  Say "updated to $(git rev-parse --short HEAD), syntax checks passed"
}

# 5. restart
if ($up) {
  if ($old -eq $new) { Say "nothing new; the board keeps running"; Finish 0 }
  $act = Get-Active
  if (-not $act.Ok) { Fail "board.db became unreadable" }
  $ids = @($act.Ids)
  if ($ids.Count) { $before = @($ids); Say "a run started meanwhile ($($ids -join ',')); the board resumes it after the restart" }
  # ask the board to restart itself (it saves its state first). Only when it does not answer is the process that owns
  # the port stopped by hand (no save: the board's own recovery picks up from the last one), then started again.
  if (Request-Restart) { Say "the board is restarting itself (state saved first)" }
  else {
    Say "the board did not accept a restart request; stopping it by process id"
    $owner = @(Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique)
    if (-not $owner.Count) { Fail "cannot find the process listening on port $port; restart the board by hand" }
    foreach ($id in $owner) { Stop-Process -Id $id -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Seconds 2
    if (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) { Fail "port $port is still in use after stopping the server; not starting a second one" }
    Start-Board
  }
} else {
  Start-Board
}

# 6. health
$want = Short (git rev-parse HEAD)
$ok = $false
for ($i = 0; $i -lt 90 -and -not $ok; $i++) {
  Start-Sleep -Seconds 2
  $h = Get-Health
  if ($h -and $h.running -eq $want) { $ok = $true }
}
if (-not $ok) { Fail "the board did not report health on commit $want within 3 minutes (see $data\logs)" }
Say "board healthy on port $port at $want"

# 7. previously active threads: each must still exist, and one that was running must run again (agent process alive)
if ($before.Count) {
  $list = $before -join ","
  $states = @()
  for ($i = 0; $i -lt 30; $i++) {
    $states = @(& $py -I (Join-Path $dir "scripts\running_threads.py") --data $data --states $list 2>$null)
    if ($LASTEXITCODE -ne 0) { Fail "board.db unreadable after the restart" }
    if (-not ($states | Where-Object { $_ -like "*=running-dead" })) { break }
    Start-Sleep -Seconds 3
  }
  foreach ($tid in $before) {
    if (-not ($states | Where-Object { $_ -like "$tid=*" })) { Fail "thread $tid is missing after the restart" }
    if ($states | Where-Object { $_ -eq "$tid=running-dead" }) { Fail "thread $tid says running but its agent process is gone after the restart" }
  }
  Say "threads that were active, now: $($states -join ' ')"
}
Say "done"
Finish 0
