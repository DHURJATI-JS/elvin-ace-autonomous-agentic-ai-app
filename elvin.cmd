@echo off
rem elvin start ^| stop ^| status ^| restart ^| install ^| --system "why is it busy?"   (see scripts\elvin.ps1)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\elvin.ps1" %*
exit /b %ERRORLEVEL%
