@echo off
rem Elvin Ace one-click installer (safe to run again: .env and data are kept).
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\elvin.ps1" install
if not defined NOPAUSE pause
