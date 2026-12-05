@echo off
setlocal
pushd "%~dp0"
py -3 -m autodev.pilot %*
set "result=%errorlevel%"
popd
exit /b %result%
