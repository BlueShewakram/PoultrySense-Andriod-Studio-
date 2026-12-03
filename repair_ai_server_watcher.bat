@echo off
setlocal EnableExtensions
TITLE PoultrySense AI - Repair Watcher Auto-Start
COLOR 0B

echo =================================================================
echo     POULTRYSENSE AI - PC WATCHER AUTO-START REPAIR UTILITY
echo =================================================================
echo.
echo This makes the "AI Server Power" button in the app reliably start
echo the AI server on this PC, even after a reboot or a crash.
echo.

cd /d "%~dp0"

set "VBS=%~dp0start_watcher_silent.vbs"
set "GUARD=%~dp0check_watcher_silent.vbs"
set "PYW=%~dp0poultrysense_ai\venv\Scripts\pythonw.exe"

if not exist "%PYW%" (
    echo [ERROR] Missing Python environment:
    echo         %PYW%
    echo         Run setup_ai_server.bat first.
    pause
    exit /b 1
)

if not exist "%VBS%" (
    echo [ERROR] Missing watcher supervisor:
    echo         %VBS%
    pause
    exit /b 1
)

if not exist "%GUARD%" (
    echo [ERROR] Missing watchdog guard:
    echo         %GUARD%
    pause
    exit /b 1
)

echo [1/4] Starting the watcher now...
start "" wscript.exe "%VBS%"
timeout /t 2 /nobreak >nul
echo       Done.

echo [2/4] Installing logon auto-start...
schtasks /Create /TN "PoultrySenseWatcher" /TR "wscript.exe \"%VBS%\"" /SC ONLOGON /RL LIMITED /F >nul 2>&1
if errorlevel 1 (
    echo       [WARN] Could not register the scheduled task. Falling back to the Startup folder.
) else (
    echo       Registered task: PoultrySenseWatcher
)

echo [3/4] Installing watchdog auto-start every 2 minutes...
schtasks /Create /TN "PoultrySenseWatcherGuard" /TR "wscript.exe \"%GUARD%\"" /SC MINUTE /MO 2 /RL LIMITED /F >nul 2>&1
if errorlevel 1 (
    echo       [WARN] Could not register the watchdog task.
) else (
    echo       Registered task: PoultrySenseWatcherGuard
)

echo [4/4] Installing Startup folder fallback...
set "STARTUP=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
if exist "%STARTUP%" (
    > "%STARTUP%\PoultrySense_Watcher.bat" echo @echo off
    >> "%STARTUP%\PoultrySense_Watcher.bat" echo start "" wscript.exe "%VBS%"
    echo       Updated: %STARTUP%\PoultrySense_Watcher.bat
) else (
    echo       [WARN] Startup folder not found.
)

echo.
echo =================================================================
echo [OK] Repair complete.
echo      The watcher is running and will restart automatically.
echo      Press the AI Server power button in the app again.
echo =================================================================
echo.
pause
exit /b 0
