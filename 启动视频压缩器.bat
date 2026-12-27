@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title FramePress
set "PYTHONUTF8=1"
set "PYTHONUNBUFFERED=1"

where py >nul 2>nul
if not errorlevel 1 (
    py -3 launch.py %*
    goto :end
)

where python >nul 2>nul
if not errorlevel 1 (
    python launch.py %*
    goto :end
)

echo.
echo  Python 3.9 or newer was not found.
echo  Install it from https://www.python.org/downloads/ and tick "Add Python to PATH".
echo  Then double-click this file again.
echo.
pause
goto :eof

:end
if errorlevel 1 (
    echo.
    echo  The local service exited with an error. See the messages above.
    pause
)
endlocal
