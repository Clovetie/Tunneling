@echo off
setlocal EnableExtensions
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
where py >nul 2>nul
if %errorlevel%==0 (
    py -3 "%~dp0roblox-bridge\arena_launcher.py" %*
) else (
    python "%~dp0roblox-bridge\arena_launcher.py" %*
)
set "ARENA_EXIT=%errorlevel%"
if not "%ARENA_EXIT%"=="0" pause
endlocal & exit /b %ARENA_EXIT%
