@echo off
setlocal EnableExtensions DisableDelayedExpansion
title Smart Scale - Admin Web

cd /d "%~dp0admin-web" 2>nul
if errorlevel 1 (
    echo [LOI] Khong tim thay thu muc admin-web: "%~dp0admin-web"
    goto :error
)
if not exist "package.json" (
    echo [LOI] Khong tim thay package.json trong "%~dp0admin-web".
    goto :error
)
"%SystemRoot%\System32\where.exe" node.exe >nul 2>&1
if errorlevel 1 (
    echo [LOI] Khong tim thay Node.js trong PATH. Hay kiem tra cai dat Node.js.
    goto :error
)
"%SystemRoot%\System32\where.exe" npm.cmd >nul 2>&1
if errorlevel 1 (
    echo [LOI] Khong tim thay npm.cmd trong PATH. Hay kiem tra cai dat npm.
    goto :error
)

"%SystemRoot%\System32\netstat.exe" -ano -p tcp | "%SystemRoot%\System32\findstr.exe" /R /C:":5173 .*LISTENING" >nul
if not errorlevel 1 (
    echo [LOI] Cong 5173 dang duoc su dung. Khong khoi chay Admin Web trung lap.
    echo [LOI] Admin Web se khong tu dong chuyen sang cong khac.
    goto :error
)

echo [INFO] Khoi chay Admin Web tai http://127.0.0.1:5173
echo [INFO] Nhan Ctrl+C de dung server.
call npm.cmd run dev -- --host 127.0.0.1 --port 5173 --strictPort
set "SERVER_EXIT_CODE=%ERRORLEVEL%"
echo.
echo [INFO] Admin Web da dung. Ma thoat: %SERVER_EXIT_CODE%
if not "%SERVER_EXIT_CODE%"=="0" echo [LOI] Xem log Vite o tren; cong 5173 co the vua bi chiem hoac thieu dependency.
pause
exit /b %SERVER_EXIT_CODE%

:error
pause
exit /b 1
