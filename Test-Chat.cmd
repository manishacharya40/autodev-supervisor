@echo off
call "%~dp0Run-AutoDev-Python.cmd" -m autodev.desktop --test-send %*
exit /b %errorlevel%
