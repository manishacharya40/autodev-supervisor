@echo off
setlocal
pushd "%~dp0"
py -3 -m autodev.desktop %*
set "result=%errorlevel%"
popd
exit /b %result%
