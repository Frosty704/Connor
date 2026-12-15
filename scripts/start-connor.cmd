@echo off
rem Launch Connor (Electron UI; it starts the Python core itself).
setlocal
set "ROOT=%~dp0.."
set "ELECTRON=%ROOT%\app\node_modules\electron\dist\electron.exe"
if not exist "%ELECTRON%" (
  echo Connor is not set up yet. Run scripts\setup.cmd first.
  pause
  exit /b 1
)
start "Connor" "%ELECTRON%" "%ROOT%\app" %*
