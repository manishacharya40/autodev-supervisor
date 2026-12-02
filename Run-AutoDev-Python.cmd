@echo off
setlocal
pushd "%~dp0"
where py.exe >nul 2>nul
if not errorlevel 1 goto python_launcher
if exist "%USERPROFILE%\TradingApp\ATM-Pro\.venv\Scripts\python.exe" goto known_python
where python.exe >nul 2>nul
if not errorlevel 1 goto path_python
echo Python 3 was not found. Install Python or add it to PATH.
set "result=1"
goto finish

:python_launcher
py -3 %*
goto save_result

:known_python
"%USERPROFILE%\TradingApp\ATM-Pro\.venv\Scripts\python.exe" %*
goto save_result

:path_python
python.exe %*

:save_result
set "result=%errorlevel%"
:finish
popd
pause
exit /b %result%
