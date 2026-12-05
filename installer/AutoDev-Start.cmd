@echo off
setlocal
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -File "%~dp0AutoDev-Start.ps1"
set "AUTODEV_RESULT=%ERRORLEVEL%"
if /I not "%~1"=="--sign-in" pause
exit /b %AUTODEV_RESULT%
