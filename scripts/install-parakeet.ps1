# Installs the model for the "parakeet" speech-recognition engine (NVIDIA parakeet-unified-en-0.6b,
# sherpa-onnx export) into Connor\models\parakeet\. Pinned URL, size and SHA-256; idempotent. About
# 500 MB to download, 630 MB on disk. Nothing is installed outside the Connor folder.
#   scripts\install-parakeet.ps1 [-Force] [-From <folder with the model files>]
param([switch]$Force, [string]$From)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$py = Join-Path $root 'core\.venv\Scripts\python.exe'
if (-not (Test-Path $py)) { throw "Python venv not found: $py (run scripts\setup.cmd first)" }
$argv = @('-m', 'connor.voice.parakeet_install')
if ($Force) { $argv += '--force' }
if ($From) { $argv += @('--from', $From) }
Push-Location (Join-Path $root 'core')
try { & $py @argv; exit $LASTEXITCODE } finally { Pop-Location }
