@echo off
call "%~dp0Run-AutoDev-Python.cmd" -m autodev.sandbox_review
exit /b %errorlevel%
