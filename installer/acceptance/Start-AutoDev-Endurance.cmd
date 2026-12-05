@echo off
setlocal
cd /d "%~dp0"
set "AUTODEV_REVIEW_BROWSER="
".\runtime\python.exe" ".\Run-AutoDev-Endurance.py" --sandbox manishacharya40/autodev-sandbox --issue 1 --comment 7336472066 --author 133056452 --opencode-config TradingApp/ATM-Pro/tools/supervisor_bridge/config.json
set "AUTODEV_RESULT=%ERRORLEVEL%"
pause
exit /b %AUTODEV_RESULT%
