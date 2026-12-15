# Installs the "parakeet_gpu" speech-recognition engine: NeMo-Speech.cpp's CUDA server into
# Connor\tools\nemo-speech\, and NVIDIA parakeet-unified-en-0.6b, converted here, into
# Connor\models\parakeet-gpu\. Pinned URLs, sizes and SHA-256; idempotent. About 3 GB to download, 1.3 GB
# on disk. Nothing is installed outside the Connor folder.
#   scripts\install-parakeet-gpu.ps1 [-Force] [-From <folder with the .nemo or the finished model>]
param([switch]$Force, [string]$From)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$py = Join-Path $root 'core\.venv\Scripts\python.exe'
if (-not (Test-Path $py)) { throw "Python venv not found: $py (run scripts\setup.cmd first)" }
$argv = @('-m', 'connor.voice.parakeet_gpu_install')
if ($Force) { $argv += '--force' }
if ($From) { $argv += @('--from', $From) }
Push-Location (Join-Path $root 'core')
try { & $py @argv; exit $LASTEXITCODE } finally { Pop-Location }
