@echo off
rem Starts the board on http://127.0.0.1:7820 and opens it in your browser.
rem Python 3.11+: the one uv manages if uv is installed, else the py launcher, else python on PATH.
cd /d "%~dp0"
set PY=
if not exist ".venv\Scripts\python.exe" where uv >nul 2>nul && uv sync --quiet
if exist ".venv\Scripts\python.exe" set PY=.venv\Scripts\python.exe
if not defined PY where uv >nul 2>nul && for /f "delims=" %%p in ('uv python find 3.11 2^>nul') do set PY=%%p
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
