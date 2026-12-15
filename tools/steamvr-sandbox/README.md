# SteamVR sandbox (headless, isolated)

> **This starts SteamVR.** Never run it without the user's explicit permission.
> The Connor core itself never starts SteamVR; it only attaches to an already running one.

`sandbox-run.ps1` runs a Python check script against a SteamVR that uses the
**null HMD driver** and a **throwaway config directory**. The user's real SteamVR
settings, auto-launch apps (`appconfig.json`) and drivers stay out of it.

## Usage

```powershell
# from the repo root, with SteamVR fully closed
tools\steamvr-sandbox\sandbox-run.cmd                      # runs core\tests\vr\sandbox_check.py
tools\steamvr-sandbox\sandbox-run.cmd -Script path\to\other.py -TimeoutSec 180
```

Exit code: the script's exit code. `2` means SteamVR was already running (nothing
was started). `3` means no runtime was found. `10` means real config files changed.
`124` means the script timed out.

## What it does

1. **Aborts** if any `vrserver`, `vrmonitor`, `vrcompositor`, `vrdashboard`,
   `vrstartup`, `vrwebhelper` or related process is running.
2. Reads `%LOCALAPPDATA%\openvr\openvrpaths.vrpath` **read-only** to find the
   runtime (`runtime[]` entry that contains `bin\win64\vrserver.exe`).
3. Backs up the watched real files to `backup\<timestamp>\`, then copies
   `sandbox-config\` to a fresh `config\`.
4. Starts the Python script with these environment variables, set for that child
   process only: `VR_CONFIG_PATH=<here>\config`, `VR_LOG_PATH=<here>\logs`,
   `VR_OVERRIDE=<runtime>`, and `CONNOR_STEAMVR_SANDBOX=1`.
   `sandbox_check.py` refuses to run without these.
5. After the script exits or times out, it kills only the `vr*` processes that
   **started during this run**. It records the process IDs that existed before
   the run and checks process start times.
6. Compares the SHA-256 hash and modification time of the real
   `steamvr.vrsettings`, `appconfig.json` (for every `config` dir in
   openvrpaths and `C:\Program Files (x86)\Steam\config`) and
   `openvrpaths.vrpath` against the earlier copies. Any change is printed **in
   red**. If `openvrpaths.vrpath` changed, it is restored from the backup
   automatically. The other files are only reported, and their backups stay in
   `backup\`.

## Sandbox settings (`sandbox-config/steamvr.vrsettings`)

These are the key names from SteamVR's `resources/settings/default.vrsettings`
and `drivers/null/resources/settings/default.vrsettings`:

| key | value | why |
|---|---|---|
| `steamvr.requireHmd` | false | no real headset |
| `steamvr.forcedDriver` | `"null"` | use the null HMD |
| `steamvr.activateMultipleDrivers` | false | don't bring up controller drivers |
| `steamvr.enableHomeApp` | false | no SteamVR Home |
| `steamvr.start{Monitor,Dashboard}FromAppLaunch` | false | no vrmonitor or dashboard windows |
| `steamvr.startOverlayAppsFromDashboard` | false | **no auto-launch overlay apps** |
| `steamvr.startCompositorFromAppLaunch` | true | needed for the mirror-texture test |
| `driver_null.enable` | true | |
| `driver_<x>.enable` | false | lighthouse, oculus, vrlink, frame_hmd/frame_controller, index, htc, and the user's external drivers `01spacecalibrator` and `questlhsync` |
| `power.autoLaunchSteamVROnButtonPress` | false | |
| `dashboard.enableDashboard` | false | |

`appconfig.json` is empty, so no registered apps are known and none auto-launch.

## Known risks / to verify on first run

- The first run checks that `VR_CONFIG_PATH`, `VR_LOG_PATH` and `VR_OVERRIDE`
  are honoured by the `vrserver` that `openvr_api.dll` spawns. The
  real-config hash check in step 6 catches it if they are not.
- If the Steam client is running, SteamVR may still talk to it. For example, it
  may show "SteamVR is running" in the Steam UI. Nothing is launched through Steam.
- The null driver may open a desktop window for the virtual display. It closes
  with SteamVR.
- `sandbox_check.py` writes `logs\mirror_left.png`, the D3D11 mirror readback of
  the left eye. It also drives Connor's real `VRRuntime` for a few seconds.
