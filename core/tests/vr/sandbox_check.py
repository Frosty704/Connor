"""Smoke test against a REAL (sandboxed, null-driver) SteamVR.

!! Calls openvr.init(), which starts SteamVR if it isn't running. !!
Refuses to run unless launched by tools/steamvr-sandbox/sandbox-run.ps1
(CONNOR_STEAMVR_SANDBOX=1 and VR_CONFIG_PATH pointing into the sandbox). Not a
pytest test (no test_ prefix).

Steps: init overlay app, create + texture + show a test overlay, set the action
manifest and read action/pose state, read HMD pose + projection, try the D3D11
mirror readback, then drive Connor's real VRRuntime for a few seconds, shutdown.
"""
from __future__ import annotations

import os
import sys
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve()
CORE = HERE.parents[2]
ROOT = CORE.parent
sys.path.insert(0, str(CORE))


def guard() -> Path:
    cfg = os.environ.get("VR_CONFIG_PATH", "")
    sandbox = (ROOT / "tools" / "steamvr-sandbox" / "config").resolve()
    if os.environ.get("CONNOR_STEAMVR_SANDBOX") != "1" or not cfg or Path(cfg).resolve() != sandbox:
        print("REFUSING: run this only via tools/steamvr-sandbox/sandbox-run.ps1 "
              "(it isolates SteamVR's config). Nothing was started.")
        sys.exit(3)
    out = Path(os.environ.get("CONNOR_SANDBOX_OUT") or (ROOT / "tools" / "steamvr-sandbox" / "logs"))
    out.mkdir(parents=True, exist_ok=True)
    return out


results: dict[str, str] = {}


def step(name):
    def deco(fn):
        def run(*a, **k):
            try:
                r = fn(*a, **k)
                results[name] = f"OK {r if r is not None else ''}".strip()
                return r
            except Exception as e:
                results[name] = f"FAIL {type(e).__name__}: {e}"
                traceback.print_exc()
                return None
        return run
    return deco


def main() -> int:
    out = guard()
    import ctypes

    import numpy as np
    import openvr

    from connor.vr.mathutil import m34_to_np, np_to_m34, translation

    print("VR_CONFIG_PATH =", os.environ.get("VR_CONFIG_PATH"))
    print("VR_OVERRIDE    =", os.environ.get("VR_OVERRIDE"))
    system = openvr.init(openvr.VRApplication_Overlay)
    try:
        @step("hmd")
        def hmd():
            model = system.getStringTrackedDeviceProperty(0, openvr.Prop_ModelNumber_String)
            size = system.getRecommendedRenderTargetSize()
            raw = system.getProjectionRaw(openvr.Eye_Left)
            e2h = m34_to_np(system.getEyeToHeadTransform(openvr.Eye_Left))
            return f"model={model!r} size={size} raw={tuple(round(x, 3) for x in raw)} eye_x={e2h[0, 3]:.4f}"

        @step("poses")
        def poses():
            arr = system.getDeviceToAbsoluteTrackingPose(
                openvr.TrackingUniverseStanding, 0.0,
                (openvr.TrackedDevicePose_t * openvr.k_unMaxTrackedDeviceCount)())
            return f"hmd_valid={bool(arr[0].bPoseIsValid)} pos={m34_to_np(arr[0].mDeviceToAbsoluteTracking)[:3, 3].round(3)}"

        @step("overlay")
        def overlay():
            ov = openvr.VROverlay()
            h = ov.createOverlay("connor.sandbox.test", "Connor sandbox test")
            ov.setOverlayWidthInMeters(h, 0.3)
            px = bytearray(bytes((0x8f, 0xc9, 0x7a, 255)) * 64 * 64)
            ov.setOverlayRaw(h, (ctypes.c_ubyte * len(px)).from_buffer(px), 64, 64, 4)
            ov.setOverlayTransformAbsolute(h, openvr.TrackingUniverseStanding, np_to_m34(openvr, translation(0, 1.6, -1)))
            ov.setOverlayInputMethod(h, openvr.VROverlayInputMethod_Mouse)
            v = openvr.HmdVector2_t()
            v.v[0], v.v[1] = 64.0, 64.0
            ov.setOverlayMouseScale(h, v)
            ov.showOverlay(h)
            time.sleep(0.5)
            ov.destroyOverlay(h)
            return "created/textured/shown/destroyed"

        @step("input")
        def input_():
            inp = openvr.VRInput()
            inp.setActionManifestPath(str((ROOT / "vr" / "actions.json").resolve()))
            s = inp.getActionSetHandle("/actions/connor")
            talk = inp.getActionHandle("/actions/connor/in/talk")
            sets = (openvr.VRActiveActionSet_t * 1)()
            sets[0].ulActionSet = s
            inp.updateActionState(sets)
            d = inp.getDigitalActionData(talk, openvr.k_ulInvalidInputValueHandle)
            return f"set={s:#x} talk_active={bool(d.bActive)} state={bool(d.bState)}"

        @step("mirror_d3d11")
        def mirror():
            from PIL import Image

            from connor.vr.mirror import D3D11Mirror
            comp = openvr.VRCompositor()
            time.sleep(1.0)
            w, h = system.getRecommendedRenderTargetSize()
            m = D3D11Mirror(system, comp, eye_aspect=w / h)
            try:
                img = m.grab(0)
            finally:
                m.close()
            Image.fromarray(img, "RGBA").save(out / "mirror_left.png")
            return f"{img.shape} mean={img[..., :3].mean():.1f} -> {out / 'mirror_left.png'}"

        hmd()
        poses()
        overlay()
        input_()
        mirror()
    finally:
        openvr.shutdown()

    # Connor's real runtime on its own thread, against the same sandbox
    @step("runtime")
    def runtime():
        import types

        from connor.config import SettingsStore
        from connor.vr.frames import LatestFrameSlot
        from connor.vr.runtime import VRRuntime
        from connor.vr.service import _default_d3d_factory, _default_fallback_grab, _default_mirror_factory

        events = []
        svc = types.SimpleNamespace(
            settings=SettingsStore(path=out / "sandbox_settings.json"),
            frame_slot=LatestFrameSlot(), action_manifest_path=(ROOT / "vr" / "actions.json").resolve(),
            emit=lambda t, d: events.append(t), publish_status=lambda s: events.append(("status", s)),
            on_talk=lambda p: None, action_edge=lambda n, p: None, voice_call=lambda m: None,
            captured=lambda *a, **k: events.append("captured"),
            _runtime_connected=lambda rt: events.append("connected"),
            _runtime_finished=lambda rt: events.append("finished"))
        svc.vr_settings = lambda: svc.settings.s.vr
        rt = VRRuntime(svc, openvr, mirror_factory=_default_mirror_factory, fallback_grab=_default_fallback_grab,
                       d3d_factory=_default_d3d_factory)
        rt.start()
        t0 = time.monotonic()
        while not rt.connected and rt.is_alive() and time.monotonic() - t0 < 15:
            time.sleep(0.1)
        if not rt.connected:
            raise RuntimeError(f"runtime did not connect (init_error={rt.init_error})")
        import struct
        svc.frame_slot.put(b"CNRF" + struct.pack("<II", 320, 200) + bytes((40, 60, 30, 255)) * (320 * 200))
        rt.call(rt.cmd_toast, "Sandbox", "toast test", "info", False)
        fut = rt.call(rt.cmd_capture_full)
        img, meta = fut.result(timeout=10)
        time.sleep(2.0)
        rt.request_stop()
        rt.join(10)
        status = [e for e in events if isinstance(e, tuple)]
        return f"capture={img.shape} via={meta.get('via')} status={status[-1][1] if status else None}"

    runtime()

    print("\n==== sandbox_check results ====")
    for k, v in results.items():
        print(f"{k:14s} {v}")
    return 0 if all(v.startswith("OK") for v in results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
