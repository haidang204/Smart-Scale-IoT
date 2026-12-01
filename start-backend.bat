@echo off
setlocal EnableExtensions DisableDelayedExpansion
title Smart Scale - Backend

cd /d "%~dp0backend" 2>nul
if errorlevel 1 (
    echo [LOI] Khong tim thay thu muc backend: "%~dp0backend"
    goto :error
)
if not exist "%~dp0backend\.venv\Scripts\python.exe" (
    echo [LOI] Khong tim thay Python: "%~dp0backend\.venv\Scripts\python.exe"
    echo Hay kiem tra moi truong ao .venv da co san.
    goto :error
)

"%SystemRoot%\System32\netstat.exe" -ano -p tcp | "%SystemRoot%\System32\findstr.exe" /R /C:":8000 .*LISTENING" >nul
if not errorlevel 1 (
    echo [LOI] Cong 8000 dang duoc su dung. Khong khoi chay Backend trung lap.
    echo Hay kiem tra cua so Backend dang mo hoac chuong trinh dang dung cong nay.
    goto :error
)

echo [INFO] Khoi chay Backend tai http://127.0.0.1:8000
echo [INFO] Nhan Ctrl+C de dung server.
"%~dp0backend\.venv\Scripts\python.exe" -m uvicorn app.main:app --host 0.0.0.0 --port 8000
set "SERVER_EXIT_CODE=%ERRORLEVEL%"
echo.
echo [INFO] Backend da dung. Ma thoat: %SERVER_EXIT_CODE%
pause
exit /b %SERVER_EXIT_CODE%

:error
pause
exit /b 1
