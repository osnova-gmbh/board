@echo off
rem Starts the board on http://127.0.0.1:7820 with a lightweight splash window until /api/health is ready.
rem Python 3.11+: local .venv first (fastest, no uv subprocess), else uv, py launcher, or python on PATH.
cd /d "%~dp0"
set PY=
if not exist ".venv\Scripts\python.exe" where uv >nul 2>nul && uv sync --quiet
set PYW=
if exist ".venv\Scripts\python.exe" set PY=.venv\Scripts\python.exe
if exist ".venv\Scripts\pythonw.exe" set PYW=.venv\Scripts\pythonw.exe
if not defined PY where uv >nul 2>nul && for /f "delims=" %%p in ('uv python find 3.11 2^>nul') do set PY=%%p
if not defined PY where py >nul 2>nul && for /f "delims=" %%p in ('py -3 -c "import sys; print(sys.executable)" 2^>nul') do set PY=%%p
if not defined PY set PY=python
if not defined PYW if exist "%PY:~0,-10%pythonw.exe" set PYW=%PY:~0,-10%pythonw.exe
set CODEX_WINDOWS_REGISTERED_CORE=
set CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY=
set CODEX_SANDBOX=
set CODEX_SANDBOX_NETWORK_DISABLED=
set CODEX_THREAD_ID=
set CODEX_SESSION_ID=
set CODEX_INTERNAL_ORIGINATOR_OVERRIDE=
set CODEX_WORK_DESKTOP=
if "%BOARD_NO_SPLASH%"=="1" (
  "%PY%" -I "%~dp0board\launcher.py" --no-splash %*
  exit /b %ERRORLEVEL%
)
if defined PYW (
  start "" "%PYW%" -I "%~dp0board\launcher.py" %*
  exit /b 0
)
"%PY%" -I "%~dp0board\launcher.py" %*
