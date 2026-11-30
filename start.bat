@echo off
setlocal DisableDelayedExpansion
set "SF_LAUNCHER=%~dp0scripts\local_reading.py"
py.exe -3.12 -c "pass" >nul 2>&1
if errorlevel 1 goto :use_python
py.exe -3.12 -I "%SF_LAUNCHER%" %*
exit /b %errorlevel%

:use_python
where python.exe >nul 2>&1
if errorlevel 1 (
    echo Install Python 3.12 and make it available on PATH.
    exit /b 1
)
python.exe -I "%SF_LAUNCHER%" %*
exit /b %errorlevel%
