@echo off
rem Elvin Ace: start everything (Docker services + app) and open the browser.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\elvin.ps1" start
if not defined NOPAUSE timeout /t 5 >nul
