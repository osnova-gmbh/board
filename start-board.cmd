@echo off
rem Starts the board on http://127.0.0.1:7820 and opens its one-time sign-in link in your browser.
rem Python 3.11+: the one uv manages if uv is installed, else the py launcher, else python on PATH.
cd /d "%~dp0"
set PY=
where uv >nul 2>nul && for /f "delims=" %%p in ('uv python find 3.11 2^>nul') do set PY=%%p
if not defined PY where py >nul 2>nul && set PY=py -3
if not defined PY set PY=python
%PY% -I server.py
