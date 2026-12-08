@echo off
setlocal EnableExtensions
title Soundtrack Launcher
cd /d "%~dp0"

set "PORT=5000"
set "URL=http://127.0.0.1:%PORT%/"
set "VENV=%~dp0.venv"
set "APP=%~dp0examples\claudeai-modern-web-music-player\app.py"

rem ---------- 1. already running: just open the browser ----------
powershell -NoProfile -Command "for ($i = 0; $i -lt 4; $i++) { try { $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 1 '%URL%api/sources'; if ($r.StatusCode -eq 200) { exit 0 } } catch {}; Start-Sleep -Milliseconds 300 }; exit 1" >nul 2>&1
if not errorlevel 1 goto :already

rem ---------- 2. port used by another program ----------
powershell -NoProfile -Command "if (Get-NetTCPConnection -LocalPort %PORT% -State Listen -ErrorAction SilentlyContinue) { exit 0 } else { exit 1 }" >nul 2>&1
if not errorlevel 1 goto :portinuse

rem ---------- 3. check python ----------
where python >nul 2>&1
if errorlevel 1 goto :nopython

rem ---------- 4. prepare venv and dependencies ----------
if not exist "%VENV%\Scripts\python.exe" goto :setup
"%VENV%\Scripts\python.exe" -c "import flask, musicdl" >nul 2>&1
if errorlevel 1 goto :setup
goto :run

:setup
echo [1/3] Creating virtual environment .venv ...
if not exist "%VENV%\Scripts\python.exe" python -m venv "%VENV%"
if errorlevel 1 goto :fail
echo [2/3] Installing musicdl and runtime dependencies ...
"%VENV%\Scripts\python.exe" -m pip install --upgrade pip
if errorlevel 1 goto :fail
"%VENV%\Scripts\python.exe" -m pip install -e .
if errorlevel 1 goto :fail
echo [3/3] Installing web player dependencies ...
"%VENV%\Scripts\python.exe" -m pip install -r examples\claudeai-modern-web-music-player\requirements.txt
if errorlevel 1 goto :fail

:run
echo.
echo Starting Soundtrack at %URL%
start "Soundtrack Server" cmd /k ""%VENV%\Scripts\python.exe" "%APP%""
powershell -NoProfile -Command "$u = '%URL%api/sources'; for ($i = 0; $i -lt 60; $i++) { try { $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 1 $u; if ($r.StatusCode -eq 200) { Start-Process '%URL%'; exit 0 } } catch {}; Start-Sleep -Milliseconds 500 }; exit 1"
if errorlevel 1 goto :timeout
exit /b 0

:already
echo Soundtrack is already running: %URL%
start "" "%URL%"
exit /b 0

:portinuse
echo [ERROR] Port %PORT% is already in use by another program.
echo Close that program or change PORT at the top of this file.
pause
exit /b 1

:nopython
echo [ERROR] Python not found in PATH. Install Python first.
pause
exit /b 1

:fail
echo.
echo [ERROR] Installation failed. Check the output above.
pause
exit /b 1

:timeout
echo.
echo [ERROR] Server did not start in time. Check the "Soundtrack Server" window.
pause
exit /b 1