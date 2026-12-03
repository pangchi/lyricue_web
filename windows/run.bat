@echo off
rem Double-click: demo mode, no Spotify account needed. Or run with arguments, e.g.
rem   windows\run.bat            (real Spotify)   windows\run.bat -Prefix /lyricue
if "%~1"=="" (
  powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0run.ps1" -Demo -Offline
) else (
  powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0run.ps1" %*
)
if errorlevel 1 pause
