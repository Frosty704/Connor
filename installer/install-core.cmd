@echo off
rem Sets up Connor's Python for the Windows installer (Connor-Setup-<version>.exe). Setup runs it hidden, one step at a
rem time, after copying the files. It can be run by hand too (installed copy: runtime\install-core.cmd [step]). It is
rem safe to run again: that is how a failed install is retried, and how an upgrade brings core\.venv in line with
rem core\requirements.txt.
rem
rem   python    uv downloads Python 3.11 into runtime\python (a private copy: PATH, the registry and any Python you
rem             have are not used). Skipped when core\.venv already exists.
rem   venv      uv makes core\.venv with it (skipped when core\.venv already exists, so an upgrade keeps it)
rem   packages  uv installs core\requirements.txt into core\.venv (CONNOR_REQUIREMENTS names another file: the
rem             installer's stub test uses that)
rem   finish    deletes the download cache runtime\uv-cache and makes data\ and models\
rem   all       the four in order (the default)
rem
rem Everything is appended to install.log. Exit code: 0 worked, 11 python, 12 venv, 13 packages failed, 2 or 3 the
rem folder or runtime\uv.exe is missing, 4 unknown step.
setlocal EnableExtensions
set "ROOT=%~dp0.."
pushd "%ROOT%" || exit /b 2
set "ROOT=%CD%"
set "WHAT=%~1"
if not defined WHAT set "WHAT=all"
call :main >> "%ROOT%\install.log" 2>&1
set "RC=%ERRORLEVEL%"
popd
exit /b %RC%

:main
echo.
echo [connor-setup] %DATE% %TIME% step "%WHAT%" in %ROOT%
set "UV=%ROOT%\runtime\uv.exe"
if not exist "%UV%" (
  echo [connor-setup] FAILED: runtime\uv.exe is missing, so this copy of Connor is damaged. Run Setup again.
  exit /b 3
)
rem Keep everything inside the Connor folder and ignore this PC's Python and uv settings.
set "UV_PYTHON_INSTALL_DIR=%ROOT%\runtime\python"
set "UV_CACHE_DIR=%ROOT%\runtime\uv-cache"
set "UV_PYTHON_PREFERENCE=only-managed"
set "UV_NO_CONFIG=1"
set "UV_NO_PROGRESS=1"
set "UV_HTTP_TIMEOUT=120"
set "PYTHONPATH="
set "VIRTUAL_ENV="
set "REQ=%ROOT%\core\requirements.txt"
if defined CONNOR_REQUIREMENTS set "REQ=%CONNOR_REQUIREMENTS%"
set "RUN=%WHAT%"
if /i "%WHAT%"=="all" set "RUN=python venv packages finish"
set "FAILED="
for %%S in (%RUN%) do if not defined FAILED call :step_%%S || set "FAILED=4"
if defined FAILED exit /b %FAILED%
exit /b 0

:step_python
if exist "core\.venv\Scripts\python.exe" (
  echo [connor-setup] core\.venv already exists, so Python is not downloaded again
  exit /b 0
)
echo [connor-setup] downloading Python 3.11 into runtime\python
"%UV%" python install 3.11 --no-bin --no-registry
if errorlevel 1 (
  echo [connor-setup] FAILED: Python 3.11 could not be downloaded. Check the internet connection, then run Setup again.
  set "FAILED=11"
)
exit /b 0

:step_venv
if exist "core\.venv\Scripts\python.exe" (
  echo [connor-setup] core\.venv already exists, keeping it
  exit /b 0
)
echo [connor-setup] making core\.venv
"%UV%" venv "core\.venv" --python 3.11 --seed --clear
if errorlevel 1 (
  echo [connor-setup] FAILED: the Python environment could not be made. Run Setup again.
  set "FAILED=12"
)
exit /b 0

:step_packages
echo [connor-setup] installing %REQ%
"%UV%" pip install --python "core\.venv\Scripts\python.exe" -r "%REQ%"
if errorlevel 1 (
  echo [connor-setup] FAILED: the Python packages could not be installed. Check the internet connection and the free space on this drive, then run Setup again. It carries on where it stopped.
  set "FAILED=13"
)
exit /b 0

:step_finish
rem Success: the download cache is not needed any more (the packages in core\.venv are separate files).
if exist "runtime\uv-cache" rmdir /s /q "runtime\uv-cache"
if not exist data mkdir data
if not exist models mkdir models
echo [connor-setup] done
exit /b 0
