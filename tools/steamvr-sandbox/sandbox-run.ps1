<#
.SYNOPSIS
  Run a Python check script against an ISOLATED, headless SteamVR (null driver).

.DESCRIPTION
  !! This STARTS SteamVR (vrserver etc.) in a sandboxed configuration. !!
  Only run it after the user has explicitly agreed.

  1. Aborts if any SteamVR process is already running.
  2. Locates the SteamVR runtime from %LOCALAPPDATA%\openvr\openvrpaths.vrpath (read-only).
  3. Copies sandbox-config\ into a fresh config\ folder next to this script.
  4. Sets VR_CONFIG_PATH / VR_LOG_PATH / VR_OVERRIDE for the child process only.
  5. Runs the Python script (default: core\tests\vr\sandbox_check.py).
  6. Kills only SteamVR processes that were started during this run.
  7. Verifies the user's real SteamVR config files were not modified (prints LOUDLY if they were;
     openvrpaths.vrpath is restored from a backup if it changed).

.PARAMETER Script
  Python script to run (relative to the repo root or absolute).
.PARAMETER TimeoutSec
  Kill the child after this many seconds.
#>
param(
    [string]$Script = "core\tests\vr\sandbox_check.py",
    [int]$TimeoutSec = 120
)

$ErrorActionPreference = "Stop"
$Here = $PSScriptRoot
$Root = (Resolve-Path (Join-Path $Here "..\..")).Path
$Python = Join-Path $Root "core\.venv\Scripts\python.exe"
$VrNames = @("vrserver", "vrmonitor", "vrcompositor", "vrdashboard", "vrstartup", "vrwebhelper",
             "vrservice", "vrpathreg", "vrprismhost", "vrcmd")

function Loud([string]$msg) {
    Write-Host ""
    Write-Host ("!" * 78) -ForegroundColor Red
    Write-Host "!! $msg" -ForegroundColor Red
    Write-Host ("!" * 78) -ForegroundColor Red
    Write-Host ""
}

# ---------------------------------------------------------------- (a) nothing VR may be running
$running = Get-Process -Name $VrNames -ErrorAction SilentlyContinue
if ($running) {
    Loud "SteamVR processes are already running - aborting so we never touch a live session:"
    $running | Format-Table Id, ProcessName, StartTime -AutoSize | Out-Host
    exit 2
}

# ---------------------------------------------------------------- (b) locate runtime (read-only)
$VrPathFile = Join-Path $env:LOCALAPPDATA "openvr\openvrpaths.vrpath"
if (-not (Test-Path $VrPathFile)) { Loud "openvrpaths.vrpath not found: $VrPathFile"; exit 3 }
$vrpaths = Get-Content $VrPathFile -Raw | ConvertFrom-Json
$Runtime = $vrpaths.runtime | Where-Object { Test-Path (Join-Path $_ "bin\win64\vrserver.exe") } | Select-Object -First 1
if (-not $Runtime) { Loud "No SteamVR runtime with bin\win64\vrserver.exe listed in $VrPathFile"; exit 3 }
$RealConfigDirs = @($vrpaths.config) + @("C:\Program Files (x86)\Steam\config") |
    Where-Object { $_ } | ForEach-Object { $_.ToLowerInvariant().TrimEnd('\') } | Select-Object -Unique
Write-Host "SteamVR runtime : $Runtime"
Write-Host "Real config dirs: $($RealConfigDirs -join ', ')"

# ---------------------------------------------------------------- snapshot real files
$Watched = @($VrPathFile)
foreach ($d in $RealConfigDirs) {
    foreach ($f in @("steamvr.vrsettings", "appconfig.json")) { $Watched += (Join-Path $d $f) }
}
$Backup = Join-Path $Here ("backup\" + (Get-Date -Format "yyyyMMdd-HHmmss"))
New-Item -ItemType Directory -Force -Path $Backup | Out-Null
$Before = @{}
$i = 0
foreach ($f in $Watched) {
    if (Test-Path $f) {
        $item = Get-Item $f
        $Before[$f] = @{ Hash = (Get-FileHash $f -Algorithm SHA256).Hash; MTime = $item.LastWriteTimeUtc; Size = $item.Length;
                         Copy = (Join-Path $Backup ("{0}_{1}" -f $i, $item.Name)) }
        Copy-Item $f $Before[$f].Copy
    } else {
        $Before[$f] = $null
    }
    $i++
}
Write-Host "Backed up watched files to $Backup"

# ---------------------------------------------------------------- (c) fresh sandbox config
$Config = Join-Path $Here "config"
$Logs = Join-Path $Here "logs"
if (Test-Path $Config) { Remove-Item $Config -Recurse -Force }
New-Item -ItemType Directory -Force -Path $Config, $Logs | Out-Null
Copy-Item (Join-Path $Here "sandbox-config\*") $Config -Recurse

# ---------------------------------------------------------------- (d)+(e) run the check with child-only env
$ScriptPath = if ([IO.Path]::IsPathRooted($Script)) { $Script } else { Join-Path $Root $Script }
$baseline = @{}
Get-Process | ForEach-Object { $baseline[$_.Id] = $true }
$StartTime = Get-Date

$psi = New-Object System.Diagnostics.ProcessStartInfo
$psi.FileName = $Python
$psi.Arguments = "-u `"$ScriptPath`""
$psi.WorkingDirectory = $Root
$psi.UseShellExecute = $false
$psi.EnvironmentVariables["VR_CONFIG_PATH"] = $Config
$psi.EnvironmentVariables["VR_LOG_PATH"] = $Logs
$psi.EnvironmentVariables["VR_OVERRIDE"] = $Runtime
$psi.EnvironmentVariables["CONNOR_STEAMVR_SANDBOX"] = "1"
$psi.EnvironmentVariables["CONNOR_SANDBOX_OUT"] = $Logs

Write-Host "Running: $Python $ScriptPath  (timeout ${TimeoutSec}s)"
$proc = [System.Diagnostics.Process]::Start($psi)
$exited = $proc.WaitForExit($TimeoutSec * 1000)
if (-not $exited) {
    Loud "Check script timed out after ${TimeoutSec}s - killing it"
    try { $proc.Kill() } catch {}
    $code = 124
} else {
    $code = $proc.ExitCode
}

# ---------------------------------------------------------------- (f) kill only VR processes we started
function Stop-OurVr {
    $ours = Get-Process -Name $VrNames -ErrorAction SilentlyContinue |
        Where-Object { -not $baseline.ContainsKey($_.Id) -and $_.StartTime -ge $StartTime.AddSeconds(-1) }
    foreach ($p in $ours) {
        Write-Host "Stopping sandbox process $($p.ProcessName) ($($p.Id))"
        try { Stop-Process -Id $p.Id -Force -ErrorAction Stop } catch { Write-Host "  (already gone)" }
    }
    return @($ours).Count
}
Start-Sleep -Seconds 3        # give SteamVR a moment to exit on its own after VR_Shutdown
$n = Stop-OurVr
if ($n -gt 0) { Start-Sleep -Seconds 2; Stop-OurVr | Out-Null }
$left = Get-Process -Name $VrNames -ErrorAction SilentlyContinue
if ($left) { Loud "VR processes still running after cleanup:"; $left | Format-Table Id, ProcessName, StartTime | Out-Host }

# ---------------------------------------------------------------- (g) verify real config untouched
$changed = @()
foreach ($f in $Watched) {
    $b = $Before[$f]
    $exists = Test-Path $f
    if ($null -eq $b) {
        if ($exists) { $changed += "$f (CREATED)" }
        continue
    }
    if (-not $exists) { $changed += "$f (DELETED)"; continue }
    $item = Get-Item $f
    $hash = (Get-FileHash $f -Algorithm SHA256).Hash
    if ($hash -ne $b.Hash -or $item.LastWriteTimeUtc -ne $b.MTime) {
        $changed += "$f (modified; backup: $($b.Copy))"
        if ($f -eq $VrPathFile -and $hash -ne $b.Hash) {
            Copy-Item $b.Copy $f -Force
            Write-Host "Restored $f from backup." -ForegroundColor Yellow
        }
    }
}
if ($changed.Count -gt 0) {
    Loud "REAL STEAMVR FILES CHANGED DURING THE SANDBOX RUN:"
    $changed | ForEach-Object { Write-Host "   $_" -ForegroundColor Red }
    Write-Host "Backups are in $Backup" -ForegroundColor Red
    if ($code -eq 0) { $code = 10 }
} else {
    Write-Host "OK: real SteamVR config files unchanged." -ForegroundColor Green
}
Write-Host "Sandbox logs: $Logs"
exit $code
