@echo off
rem Run only the Python core in this console (for development). The UI can attach with:
rem   app\node_modules\.bin\electron.cmd app --attach
setlocal
pushd "%~dp0..\core"
.venv\Scripts\python.exe -m connor %*
popd
