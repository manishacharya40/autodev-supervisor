@echo off
setlocal
set "AUTODEV_RELEASE="
set "AUTODEV_POINTER=%~dp0current.txt"
if not exist "%AUTODEV_POINTER%" set "AUTODEV_POINTER=%~dp0current.old"
findstr /R /X "[A-Za-z0-9][A-Za-z0-9.-]*" "%AUTODEV_POINTER%" >nul 2>nul
if errorlevel 1 goto missing_release
set /p AUTODEV_RELEASE=<"%AUTODEV_POINTER%"
if not defined AUTODEV_RELEASE goto missing_release
pushd "%~dp0versions\%AUTODEV_RELEASE%"
if errorlevel 1 goto missing_release
if exist "runtime\python.exe" (
  "runtime\python.exe" -m autodev.application --data "%~dp0data"
  goto finish
)
where py.exe >nul 2>nul
if not errorlevel 1 (
  py -3 -m autodev.application --data "%~dp0data"
  goto finish
)
where python.exe >nul 2>nul
if not errorlevel 1 (
  python.exe -m autodev.application --data "%~dp0data"
  goto finish
)
echo AutoDev requires Python 3.11 or later. Install Python for Windows and enable its PATH option.
echo https://www.python.org/downloads/windows/
goto finish

:finish
popd
pause
exit /b

:missing_release
echo No installed AutoDev version was found. Run the installer again.
pause
exit /b 1
