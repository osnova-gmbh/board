@echo off
rem Starts the staging board (default port 7821, isolated data/) and verifies /api/health.
setlocal
for %%I in ("%~dp0..") do set "HERE=%%~fI"
set "TARGET=%HERE%"
for %%N in ("%HERE%") do if /I "%%~nxN"=="board" set "TARGET=%HERE%\..\board-staging"
set "PY="
set "PY_ARGS="
where uv >nul 2>nul && for /f "delims=" %%p in ('uv python find 3.11 2^>nul') do set "PY=%%p"
if not defined PY (
  where py >nul 2>nul && (
    set "PY=py"
    set "PY_ARGS=-3"
  )
)
if not defined PY set "PY=python"
"%PY%" %PY_ARGS% -I "%~dp0board_env.py" start --dir "%TARGET%" %*
