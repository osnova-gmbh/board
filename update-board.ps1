# Safely updates this checkout from its upstream branch and restarts the board (Windows).
#   update-board.ps1 [-NonInteractive] [-Check] [-WaitTimeoutSeconds N]
# BOARD_PORT (7820) and BOARD_DATA (.\data) work as for start-board.cmd. The branch is the checkout's own upstream (main or staging).
# Steps: refuse a dirty tree, wait until no thread has a live run (read from BOARD_DATA\board.db), fetch, fast-forward only,
# validate locked dependencies and syntax, request a durable stop, switch and restart, verify health or roll back.
# -Check changes nothing. Without -NonInteractive it pauses before closing, so a double-click window stays readable.
param([switch]$NonInteractive, [switch]$Check, [int]$WaitTimeoutSeconds = $(if ($env:BOARD_UPDATE_WAIT) { [int]$env:BOARD_UPDATE_WAIT } else { 10800 }))
$ErrorActionPreference = "Continue"
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $dir
$port = if ($env:BOARD_PORT) { [int]$env:BOARD_PORT } else { 7820 }
$data = if ($env:BOARD_DATA) { $env:BOARD_DATA } else { Join-Path $dir "data" }
$previousData = $env:BOARD_DATA
$previousLaunch = $env:BOARD_UPDATE_LAUNCH
$previousBrowser = $env:BOARD_NO_BROWSER
$previousEnvironment = $env:UV_PROJECT_ENVIRONMENT
$env:BOARD_DATA = $data
$env:UV_PROJECT_ENVIRONMENT = $null
$cli = 'import os,sys; os.environ.update(BOARD_CANARY=str(1)); sys.path.insert(0,sys.argv.pop(1)); from board.selfupdate import updater_cli; updater_cli()'
$tries = 90
if ($env:BOARD_UPDATE_HEALTH_TRIES -match '^[1-9][0-9]*$') { $tries = [int]$env:BOARD_UPDATE_HEALTH_TRIES }

function Finish([int]$code) {
  $env:BOARD_DATA = $previousData
  $env:BOARD_UPDATE_LAUNCH = $previousLaunch
  $env:BOARD_NO_BROWSER = $previousBrowser
  $env:UV_PROJECT_ENVIRONMENT = $previousEnvironment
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

function Get-Active {   # Ok = $false when board.db is unreadable; Ids = thread codes with a live run (possibly none)
  $out = & $py -I (Join-Path $dir "scripts\running_threads.py") --data $data 2>$null
  if ($LASTEXITCODE -ne 0) { return [pscustomobject]@{ Ok = $false; Ids = @() } }
  return [pscustomobject]@{ Ok = $true; Ids = @($out | Where-Object { $_ }) }
}
function Sync-Board {
  & uv sync --locked | Out-Host
  if ($LASTEXITCODE -ne 0) { return $false }
  return (Test-Path -LiteralPath $venv -PathType Leaf)
}
function Start-Board($sha) {
  $logs = Join-Path $data "logs"
  $env:BOARD_NO_BROWSER = "1"
  $token = [guid]::NewGuid().ToString("N")
  $env:BOARD_UPDATE_LAUNCH = $token
  try {
    New-Item -ItemType Directory -Force -Path $logs -ErrorAction Stop | Out-Null
    $child = Start-Process -FilePath $env:ComSpec -ArgumentList '/d /c start-board.cmd' -WorkingDirectory $dir -WindowStyle Hidden -PassThru -ErrorAction Stop -RedirectStandardOutput (Join-Path $logs "update-$token.log") -RedirectStandardError (Join-Path $logs "update-$token.err")
  } catch {
    Say "launch failed: $_"
    return $false
  } finally {
    $env:BOARD_UPDATE_LAUNCH = $null
  }
  for ($i = 0; $i -lt $tries; $i++) {
    Start-Sleep -Seconds 2
    if ($child.HasExited) {
      if ([System.Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners().Port -contains $port) {
        Fail "port reused after failed launch; refusing rollback"
      }
      return $false
    }
    & $venv -I -c $cli $dir healthy $sha $token | Out-Null
    if ($LASTEXITCODE -eq 0 -and -not $child.HasExited) { return $true }
  }
  # A different listener must never be stopped or mistaken for our launch.
  & $venv -I -c $cli $dir cleanup $sha $token | Out-Null
  if ($LASTEXITCODE -ne 0 -or -not $child.WaitForExit(10000)) {
    Fail "cannot confirm shutdown of the failed launch; refusing to switch files under a live process"
  }
  return $false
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
$identity = & $py -I -c $cli $dir probe $old
if ($LASTEXITCODE -ne 0 -or -not $identity -or @($identity).Count -ne 1) { Fail "cannot verify Board identity or persistence on port $port" }
$up = $identity -ne "stopped"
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

# 4. Validate the exact candidate before disturbing the running checkout.
if ($up -and $old -eq $new) { Say "nothing new; the board keeps running"; Finish 0 }
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) { Fail "uv is required to install locked dependencies" }
$venv = Join-Path $dir ".venv\Scripts\python.exe"
if ($old -ne $new) {
  & $py -I -c $cli $dir prepare $new
  if ($LASTEXITCODE -ne 0) { Fail "validation failed on $(Short $new); rolled back to $(Short $old), board left as it was" }
}
if ($up) {
  $act = Get-Active
  if (-not $act.Ok) { Fail "board.db became unreadable" }
  if ($act.Ids.Count) { $before = @($act.Ids); Say "a run started meanwhile; the board resumes it after the restart" }
}
& $py -I -c $cli $dir stop $old $identity
if ($LASTEXITCODE -ne 0) { Fail "could not confirm a durable stop on port $port; checkout unchanged" }

# 5. Switch only after acknowledgment. Restore both the revision and its dependencies on failure.
$failure = $null
if ($old -ne $new) {
  git merge --ff-only --quiet $new
  if ($LASTEXITCODE -ne 0) { $failure = "fast-forward failed" }
}
if (-not $failure -and -not (Sync-Board)) { $failure = "locked dependency sync failed" }
if (-not $failure -and -not (Start-Board $new)) { $failure = "health check failed on $(Short $new)" }
if ($failure) {
  if ($old -eq $new) { Fail "$failure (see $data\logs)" }
  $current = git rev-parse HEAD
  if ($current -eq $new) {
    git reset --keep $old
    if ($LASTEXITCODE -ne 0) { Fail "$failure; rollback failed" }
  } elseif ($current -ne $old) { Fail "$failure; checkout changed unexpectedly; refusing rollback" }
  if (-not (Sync-Board)) { Fail "$failure; could not restore dependencies for $(Short $old)" }
  if (-not (Start-Board $old)) { Fail "$failure; rolled back to $(Short $old), but it is not healthy either (see $data\logs)" }
  Fail "$failure; rolled back to $(Short $old) and the board runs there again (see $data\logs)"
}
$py = $venv
Say "board healthy on port $port at $(Short $new)"

# 7. previously active threads: each must still exist, and one that was running must run again (agent process alive)
if ($before.Count) {
  $list = $before -join ","
  $states = @()
  # the board brings cut-off threads back a few at a time (board/app.py RELAUNCH_PER_ROUND, RELAUNCH_GAP): allow for that
  $rounds = [int]((60 + 10 * $before.Count) / 3)
  for ($i = 0; $i -lt $rounds; $i++) {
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
