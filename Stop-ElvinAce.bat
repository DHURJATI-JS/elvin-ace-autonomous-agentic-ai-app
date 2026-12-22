@echo off
rem Elvin Ace: stop the app (add -Docker to stop the containers too). Data is kept.
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\elvin.ps1" stop %*
if not defined NOPAUSE pause
