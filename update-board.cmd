@echo off
rem Double-click: safely updates this checkout from its upstream branch and restarts the board (see update-board.ps1).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0update-board.ps1" %*
exit /b %ERRORLEVEL%
