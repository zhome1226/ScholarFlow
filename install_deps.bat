@echo off
setlocal DisableDelayedExpansion
call "%~dp0start.bat" --setup-only %*
exit /b %errorlevel%
