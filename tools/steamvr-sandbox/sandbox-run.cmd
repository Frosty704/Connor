@echo off
rem !! Starts an ISOLATED SteamVR (null driver). Run only with the user's explicit OK. See README.md.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0sandbox-run.ps1" %*
exit /b %ERRORLEVEL%
