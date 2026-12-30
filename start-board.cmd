@echo off
rem Starts the board on http://127.0.0.1:7820 and opens it in your browser.
rem Keep the project environment synchronized. The updater already synced its launch.
setlocal
cd /d "%~dp0" || goto start_failed
set "UV_PROJECT_ENVIRONMENT="
set "PY="
where uv >nul 2>nul
if not errorlevel 1 (
    if not defined BOARD_UPDATE_LAUNCH (
        if not exist ".venv\Scripts\python.exe" if not defined UV_PYTHON (
            for /f "delims=" %%p in ('uv python find ">=3.11" 2^>nul') do set "UV_PYTHON=%%p"
        )
        call uv sync --quiet --locked
        if errorlevel 1 goto start_failed
    )
    if not exist ".venv\Scripts\python.exe" goto start_failed
)
if exist ".venv\Scripts\python.exe" set PY=.venv\Scripts\python.exe
if not defined PY where py >nul 2>nul && set PY=py -3
if not defined PY set PY=python
set CODEX_WINDOWS_REGISTERED_CORE=
set CODEX_WINDOWS_SANDBOX_PACKAGE_FAMILY=
set CODEX_SANDBOX=
set CODEX_SANDBOX_NETWORK_DISABLED=
set CODEX_THREAD_ID=
set CODEX_SESSION_ID=
set CODEX_INTERNAL_ORIGINATOR_OVERRIDE=
set CODEX_WORK_DESKTOP=
%PY% -I server.py
exit /b %errorlevel%

:start_failed
exit /b 1
