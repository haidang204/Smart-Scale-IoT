@echo off
setlocal EnableExtensions DisableDelayedExpansion
title SMART SCALE V2.1 - START SEPAY
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\windows\start-services.ps1" -Mode Sepay
set "STARTUP_EXIT_CODE=%ERRORLEVEL%"
echo.
pause
exit /b %STARTUP_EXIT_CODE%
