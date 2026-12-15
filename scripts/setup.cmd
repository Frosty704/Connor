@echo off
rem Connor one-time setup: Python venv + deps, Electron deps. Everything stays inside the Connor folder.
setlocal
set ROOT=%~dp0..
pushd "%ROOT%"

rem --- what has to be installed first (see README, "Before you start")
rem "where python" also finds the Microsoft Store shortcut named python.exe, which is not a Python. Ask it for
rem its version instead: a real Python prints "Python 3.11.9", the shortcut prints nothing on stdout.
set "PYVER="
for /f "tokens=1,2" %%a in ('python --version 2^>nul') do if /i "%%a"=="Python" set "PYVER=%%b"
if not defined PYVER (
  echo [setup] Python was not found. Install Python 3.11 from python.org, tick "Add python.exe to PATH", then run this again.
  echo [setup] If you already installed it, Windows may be answering "python" with its Microsoft Store shortcut. Turn python.exe off under Settings, Apps, Advanced app settings, App execution aliases, then run this again.
  goto :fail
)
set "PYMAJOR=" & set "PYMINOR="
for /f "tokens=1,2 delims=." %%a in ("%PYVER%") do (set "PYMAJOR=%%a" & set "PYMINOR=%%b")
set /a PYNUM=PYMAJOR*100+PYMINOR 2>nul
echo [setup] found Python %PYVER%
if %PYNUM% lss 311 (
  echo [setup] Python %PYVER% is too old. Connor needs Python 3.11 or newer. Install 3.11 from python.org, tick "Add python.exe to PATH", then run this again.
  goto :fail
)
if %PYNUM% gtr 311 (
  echo [setup] Note: Connor is tested on Python 3.11 and this is %PYVER%. A newer Python usually works but is untested here. If a package fails to install, install Python 3.11 and run this again.
)
where node >nul 2>nul || (echo [setup] Node.js was not found. Install Node.js 22.12 or newer from nodejs.org, then run this again. & goto :fail)
node -e "const [a,b]=process.versions.node.split('.').map(Number);process.exit(a>22||(a===22&&b>=12)?0:1)" || (echo [setup] Node.js 22.12 or newer is needed for Electron. Update it from nodejs.org, then run this again. & goto :fail)

if not exist core\.venv\Scripts\python.exe (
  echo [setup] creating Python venv in core\.venv
  python -m venv core\.venv || goto :fail
)
echo [setup] installing Python packages
core\.venv\Scripts\python.exe -m pip install --upgrade pip -q || goto :fail
core\.venv\Scripts\python.exe -m pip install -r core\requirements.txt || goto :fail

echo [setup] installing Electron app packages
pushd app
call npm.cmd install || (popd & goto :fail)
rem Electron 45 and later download the app itself on first use of their own launcher, not during
rem npm install. Connor starts electron.exe directly, so fetch it here.
echo [setup] downloading Electron
node node_modules\electron\install.js || (popd & goto :fail)
popd
if not exist app\node_modules\electron\dist\electron.exe (echo [setup] Electron did not download. Check the internet connection, then run this again. & goto :fail)

if not exist data mkdir data
if not exist models mkdir models
echo [setup] done. Start Connor with scripts\start-connor.cmd
popd
set RC=0
goto :end

:fail
echo [setup] FAILED (see output above)
popd
set RC=1

:end
rem Hold the window open so a double-click shows the result. "setup.cmd nopause" skips this.
if /i not "%~1"=="nopause" pause
exit /b %RC%
