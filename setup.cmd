@echo off
setlocal
powershell.exe -NoProfile -File "%~dp0setup.ps1" %*
set "CODE=%ERRORLEVEL%"
if not "%CODE%"=="0" echo Setup failed. See README.md for manual installation.
pause
exit /b %CODE%
