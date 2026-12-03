@echo off
rem Run the pytest suite on Windows (creates .venv-win on first run).
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0run.ps1" -Test
set RC=%ERRORLEVEL%
pause
exit /b %RC%
