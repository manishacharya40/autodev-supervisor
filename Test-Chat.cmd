@echo off
setlocal
pushd "%~dp0"
py -3 -m autodev.desktop --test-send %*
set "result=%errorlevel%"
popd
exit /b %result%
