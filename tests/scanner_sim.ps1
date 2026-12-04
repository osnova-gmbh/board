# Simulates a virus scanner / indexer for the flaky-test hunt: for $Seconds, keeps opening the test runs' throwaway
# state files (only %TEMP%\board-engine-test-*\state.json) for a moment, without allowing delete/rename meanwhile.
param([int]$Seconds = 60)
$end = (Get-Date).AddSeconds($Seconds)
while ((Get-Date) -lt $end) {
  foreach ($f in Get-ChildItem -Path $env:TEMP -Filter "board-engine-test-*" -Directory -ErrorAction SilentlyContinue) {
    $p = Join-Path $f.FullName "state.json"
    try {
      $s = [System.IO.File]::Open($p, 'Open', 'Read', 'Read')
      Start-Sleep -Milliseconds 30
      $s.Close()
    } catch {}
  }
}
