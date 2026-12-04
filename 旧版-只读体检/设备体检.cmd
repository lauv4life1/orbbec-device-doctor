@echo off
setlocal
chcp 65001 >nul
set "HOST=%~1"
set "PY=%~dp0runtime\python.exe"
if not exist "%PY%" (
  echo [ERROR] runtime\python.exe is missing. Keep this folder complete.
  pause
  exit /b 2
)
set "PYTHONDONTWRITEBYTECODE=1"
set "PYTHONIOENCODING=utf-8"
echo.
echo ============================================================
echo  OrbbecCap device health check (read-only)
echo  Usage: double-click, or run with the device IP as argument.
echo ============================================================
echo.
"%PY%" "%~dp0device_health.py" "%HOST%"
set "RC=%ERRORLEVEL%"
echo.
echo [done] exit code: %RC%   (0=report written, 1=connect/collect failed, 2=not found)
echo.
pause
exit /b %RC%
