# Installs the helper browser for the "webspeech" speech-recognition engine (Chrome for Testing,
# stable, win64) into Connor\tools\chrome-for-testing\<version>\. Verifies size + MD5 published
# by Google Cloud Storage; idempotent. Nothing is installed outside the Connor folder.
#   scripts\install-webspeech-browser.ps1 [-Force] [-KeepZip]
param([switch]$Force, [switch]$KeepZip)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$py = Join-Path $root 'core\.venv\Scripts\python.exe'
if (-not (Test-Path $py)) { throw "Python venv not found: $py (run scripts\setup.cmd first)" }
$argv = @('-m', 'connor.voice.webspeech_install')
if ($Force) { $argv += '--force' }
if ($KeepZip) { $argv += '--keep-zip' }
Push-Location (Join-Path $root 'core')
try { & $py @argv; exit $LASTEXITCODE } finally { Pop-Location }
