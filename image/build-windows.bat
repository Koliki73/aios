@echo off
setlocal
title SparkOS - build ISO
if not exist "%~dp0build-windows.ps1" (
  echo.
  echo   [ERROR] build-windows.ps1 not found next to this .bat
  echo   Both files must stay in the image folder.
  echo.
  pause
  exit /b 1
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0build-windows.ps1" %*
set RC=%ERRORLEVEL%
echo.
if %RC% neq 0 (
  echo [FAILED] exit code %RC%
  echo.
  echo   If you saw a wall of wsl.exe help text instead of an install,
  echo   your WSL is too old. Run this to see what is going on:
  echo.
  echo       build-windows.bat -Diagnose
  echo.
  echo   Or read the BUILD-WINDOWS.txt file in this folder - variant 2
  echo   needs no WSL at all.
) else (
  echo [OK] ISO is in the project root folder.
)
pause
exit /b %RC%
