"""Fake `openvr` module for tests - never touches SteamVR.

Exposes the subset of pyopenvr used by connor.vr.runtime: init/shutdown,
IVRSystem, IVROverlay, IVRInput, IVRCompositor, IVRApplications. Enum constants
and ctypes struct types are borrowed from the real pyopenvr module (importing
pyopenvr only loads openvr_api.dll; it does not call VR_Init). Any *function*
not implemented here raises AttributeError, so a stray real call can't leak
through.

Scenario state is plain attributes you set from a test:
    vr = FakeOpenVR()
    vr.poses[0] = hmd_4x4; vr.poses[1] = left_4x4
    vr.digital["talk"] = True
    vr.curls["skeleton_left"] = [0.1, 0.1, 0.9, 0.9, 0.9]
    vr.events.append(("Quit", 0, {}))
"""
from __future__ import annotations

import ctypes
import json
from collections import defaultdict, deque
from pathlib import Path

import numpy as np

from .mathutil import m34_to_np, np_to_m34, translation


class FakeOpenVR:
    def __init__(self) -> None:
        import openvr as real   # struct/enum definitions only
        self.__dict__["_real"] = real
        self.init_calls = 0
        self.shutdown_calls = 0
        self.init_error: BaseException | None = None
        self.initialized = False
        self.app_type = None
        # scenario
        self.poses: dict[int, np.ndarray] = {0: translation(0, 1.6, 0)}
        self.device_class: dict[int, int] = {0: real.TrackedDeviceClass_HMD,
                                             1: real.TrackedDeviceClass_Controller,
                                             2: real.TrackedDeviceClass_Controller}
        self.roles: dict[int, int] = {1: real.TrackedControllerRole_LeftHand,
                                      2: real.TrackedControllerRole_RightHand}
        self.props: dict[tuple[int, int], object] = {
            (0, real.Prop_ModelNumber_String): "Steam Frame",
            (1, real.Prop_ControllerType_String): "frame_controller",
            (2, real.Prop_ControllerType_String): "frame_controller",
            (1, real.Prop_DeviceBatteryPercentage_Float): 0.8,
            (2, real.Prop_DeviceBatteryPercentage_Float): 0.55,
        }
        self.activity_level: int = real.k_EDeviceActivityLevel_UserInteraction
        self.eye_to_head = translation(-0.032, 0.0, 0.0)
        self.raw = (-1.0, 1.0, -1.0, 1.0)
        self.render_size = (2000, 2000)
        self.events: deque = deque()
        self.overlay_events: dict[int, deque] = defaultdict(deque)
        self.digital: dict[str, bool] = {}
        self.action_poses: dict[str, np.ndarray] = {}
        self.curls: dict[str, list[float]] = {}
        self.bones: dict[str, np.ndarray] = {}
        self.haptics: list[tuple[str, float, float]] = []
        self.action_sets_log: list[list[tuple[str, int]]] = []
        self.manifest_path: str | None = None
        self.quit_acknowledged = False
        self.installed_apps: set[str] = set()
        self.app_manifests: list[tuple[str, bool]] = []
        self.autolaunch: dict[str, bool] = {}
        self.identified: list[tuple[int, str]] = []
        self.overlays: dict[int, dict] = {}
        self.fail_uploads: set[str] = set()      # overlay keys whose uploads raise RequestFailed
        # SteamVR keeps the memory block of every SetOverlayRaw for the life of the process and refuses new ones at
        # ~200 ("201 blocks are already outstanding"): one budget over all overlays, never given back
        self.raw_budget = 10 ** 9                # a test sets 201 to meet the cap
        self.raw_used = 0
        self.call_log: list[tuple] = []          # order of app-identity / input calls
        self._overlay_seq = 0
        self._names: dict[int, str] = {}
        self._ids: dict[str, int] = {}

    # ---------------------------------------------------------------- module surface
    def __getattr__(self, name: str):
        real = self.__dict__["_real"]
        v = getattr(real, name)
        if isinstance(v, int) or isinstance(v, float):
            return v
        if isinstance(v, type) and issubclass(v, (ctypes.Structure, ctypes.Union, ctypes._SimpleCData)):
            return v
        raise AttributeError(f"FakeOpenVR does not expose {name!r}")

    def init(self, app_type, pStartupInfo=None):
        self.init_calls += 1
        if self.init_error is not None:
            raise self.init_error
        self.initialized = True
        self.app_type = app_type
        return FakeSystem(self)

    def shutdown(self) -> None:
        self.shutdown_calls += 1
        self.initialized = False

    def VROverlay(self):
        self._need_init()
        return FakeOverlay(self)

    def VRInput(self):
        self._need_init()
        return FakeInput(self)

    def VRCompositor(self):
        self._need_init()
        return FakeCompositor()

    def VRApplications(self):
        self._need_init()
        return FakeApplications(self)

    def _need_init(self) -> None:
        if not self.initialized:
            raise RuntimeError("interface requested before init")

    # ---------------------------------------------------------------- helpers
    def handle(self, name: str) -> int:
        if name not in self._ids:
            h = 0x1000 + len(self._ids)
            self._ids[name] = h
            self._names[h] = name
        return self._ids[name]

    def short(self, h: int) -> str:
        return self._names.get(h, "").rsplit("/", 1)[-1]

    def overlay_by_key(self, key: str) -> dict | None:
        for o in self.overlays.values():
            if o["key"] == key:
                return o
        return None

    def push_event(self, kind: str, device: int = 0, **data) -> None:
        self.events.append((kind, device, data))

    def push_overlay_event(self, key: str, kind: str, **data) -> None:
        o = self.overlay_by_key(key)
        assert o is not None, key
        self.overlay_events[o["handle"]].append((kind, 0, data))

    def _fill_event(self, ev, item) -> None:
        kind, device, data = item
        ev.eventType = getattr(self._real, f"VREvent_{kind}") if isinstance(kind, str) else int(kind)
        ev.trackedDeviceIndex = device
        if "x" in data or "button" in data:
            ev.data.mouse.x = float(data.get("x", 0))
            ev.data.mouse.y = float(data.get("y", 0))
            ev.data.mouse.button = int(data.get("button", 1))
        if "xdelta" in data or "ydelta" in data:
            ev.data.scroll.xdelta = float(data.get("xdelta", 0))
            ev.data.scroll.ydelta = float(data.get("ydelta", 0))


class FakeSystem:
    def __init__(self, vr: FakeOpenVR) -> None:
        self.vr = vr

    def pollNextEvent(self, ev) -> bool:
        if not self.vr.events:
            return False
        self.vr._fill_event(ev, self.vr.events.popleft())
        return True

    def acknowledgeQuit_Exiting(self) -> None:
        self.vr.quit_acknowledged = True

    def getDeviceToAbsoluteTrackingPose(self, origin, predicted, arr):
        for i in range(len(arr)):
            M = self.vr.poses.get(i)
            arr[i].bPoseIsValid = M is not None
            arr[i].bDeviceIsConnected = i in self.vr.device_class
            if M is not None:
                arr[i].mDeviceToAbsoluteTracking = np_to_m34(self.vr._real, M)
        return arr

    def getEyeToHeadTransform(self, eye):
        return np_to_m34(self.vr._real, self.vr.eye_to_head)

    def getProjectionRaw(self, eye):
        return self.vr.raw

    def getRecommendedRenderTargetSize(self):
        return self.vr.render_size

    def getTrackedDeviceIndexForControllerRole(self, role):
        for i, r in self.vr.roles.items():
            if r == role:
                return i
        return self.vr._real.k_unTrackedDeviceIndexInvalid

    def getControllerRoleForTrackedDeviceIndex(self, i):
        return self.vr.roles.get(i, 0)

    def getTrackedDeviceClass(self, i):
        return self.vr.device_class.get(i, 0)

    def isTrackedDeviceConnected(self, i):
        return i in self.vr.device_class

    def getTrackedDeviceActivityLevel(self, i):
        return self.vr.activity_level

    def _prop(self, i, p):
        if (i, p) not in self.vr.props:
            raise RuntimeError("TrackedProp_UnknownProperty")
        return self.vr.props[(i, p)]

    def getStringTrackedDeviceProperty(self, i, p):
        return str(self._prop(i, p))

    def getFloatTrackedDeviceProperty(self, i, p):
        return float(self._prop(i, p))

    def getDXGIOutputInfo(self):
        return 0


class FakeOverlay:
    def __init__(self, vr: FakeOpenVR) -> None:
        self.vr = vr

    def createOverlay(self, key, name):
        if self.vr.overlay_by_key(key):
            raise RuntimeError("VROverlayError_KeyInUse")
        self.vr._overlay_seq += 1
        h = 0x100 + self.vr._overlay_seq
        self.vr.overlays[h] = {"handle": h, "key": key, "name": name, "visible": False, "width": None,
                               "raw": None, "abs": None, "rel": None, "mouse_scale": None,
                               "input_method": None, "flags": {}, "sort": 0, "uploads": 0}
        return h

    def destroyOverlay(self, h):
        self.vr.overlays.pop(h, None)

    def setOverlayWidthInMeters(self, h, w):
        self.vr.overlays[h]["width"] = w

    def setOverlaySortOrder(self, h, s):
        self.vr.overlays[h]["sort"] = s

    def setOverlayInputMethod(self, h, m):
        self.vr.overlays[h]["input_method"] = m

    def setOverlayFlag(self, h, flag, on):
        self.vr.overlays[h]["flags"][flag] = on

    def setOverlayMouseScale(self, h, v):
        self.vr.overlays[h]["mouse_scale"] = (v.v[0], v.v[1])

    def setOverlayRaw(self, h, buf, w, hgt, bpp):
        assert bpp in (1, 3, 4)
        o = self.vr.overlays[h]
        o["raw_calls"] = o.get("raw_calls", 0) + 1
        if o["key"] in self.vr.fail_uploads:
            raise RuntimeError("OverlayError_RequestFailed")
        if self.vr.raw_used >= self.vr.raw_budget:
            # what pyopenvr raises: the class says it, the message is empty (str(e) == '')
            self.vr._real.error_code.OverlayError.check_error_value(self.vr._real.VROverlayError_RequestFailed)
        self.vr.raw_used += 1
        data = bytes(buf)
        assert len(data) == w * hgt * bpp, "buffer size mismatch"
        o["raw"] = (w, hgt, bpp, data)
        o["uploads"] += 1

    def setOverlayTexture(self, h, tex):
        o = self.vr.overlays[h]
        o["tex_calls"] = o.get("tex_calls", 0) + 1
        if o["key"] in self.vr.fail_uploads:
            raise RuntimeError("OverlayError_RequestFailed")
        o["texture"] = (tex.handle, tex.eType, tex.eColorSpace)
        o["uploads"] += 1

    def setOverlayAlpha(self, h, a):
        self.vr.overlays[h]["alpha"] = a

    def setOverlayColor(self, h, r, g, b):
        self.vr.overlays[h]["color"] = (r, g, b)

    def setOverlayFromFile(self, h, path):
        self.vr.overlays[h]["file"] = path

    def isOverlayVisible(self, h):
        o = self.vr.overlays.get(h)
        return bool(o and (o["visible"] or o.get("dashboard_shown")))

    def createDashboardOverlay(self, key, name):
        main = self.createOverlay(key, name)
        thumb = self.createOverlay(key + ".thumb", name + " thumbnail")
        self.vr.overlays[main]["dashboard"] = True
        self.vr.call_log.append(("createDashboardOverlay", key))
        return main, thumb

    def setOverlayTransformAbsolute(self, h, origin, m):
        o = self.vr.overlays[h]
        o["abs"], o["rel"] = m34_to_np(m), None

    def setOverlayTransformTrackedDeviceRelative(self, h, dev, m):
        o = self.vr.overlays[h]
        o["rel"], o["abs"] = (dev, m34_to_np(m)), None

    def showOverlay(self, h):
        self.vr.overlays[h]["visible"] = True

    def hideOverlay(self, h):
        self.vr.overlays[h]["visible"] = False

    def pollNextOverlayEvent(self, h, ev):
        q = self.vr.overlay_events.get(h)
        if not q:
            return False, ev
        self.vr._fill_event(ev, q.popleft())
        return True, ev


class FakeInput:
    def __init__(self, vr: FakeOpenVR) -> None:
        self.vr = vr

    def setActionManifestPath(self, path):
        p = Path(path)
        assert p.is_absolute(), "action manifest path must be absolute"
        json.loads(p.read_text(encoding="utf-8"))          # must be valid JSON
        self.vr.manifest_path = str(p)
        self.vr.call_log.append(("setActionManifestPath", str(p)))

    def getActionSetHandle(self, name):
        return self.vr.handle(name)

    def getActionHandle(self, name):
        return self.vr.handle(name)

    def getInputSourceHandle(self, path):
        return self.vr.handle(path)

    def updateActionState(self, sets):
        self.vr.action_sets_log.append([(self.vr._names.get(s.ulActionSet, "?"), s.nPriority) for s in sets])
        return sets

    def getDigitalActionData(self, h, restrict):
        d = self.vr._real.InputDigitalActionData_t()
        name = self.vr.short(h)
        if restrict:
            hand = self.vr._names.get(restrict, "").rsplit("/", 1)[-1]
            state = self.vr.digital.get(f"{name}@{hand}", self.vr.digital.get(name, False))
        else:
            state = self.vr.digital.get(name, False)
        d.bActive = True
        d.bState = bool(state)
        return d

    def getPoseActionDataRelativeToNow(self, h, origin, t, restrict):
        d = self.vr._real.InputPoseActionData_t()
        M = self.vr.action_poses.get(self.vr.short(h))
        d.bActive = M is not None
        d.pose.bPoseIsValid = M is not None
        if M is not None:
            d.pose.mDeviceToAbsoluteTracking = np_to_m34(self.vr._real, M)
        return d

    def getSkeletalSummaryData(self, h, summary_type):
        c = self.vr.curls.get(self.vr.short(h))
        if c is None:
            raise RuntimeError("VRInputError_NoData")
        d = self.vr._real.VRSkeletalSummaryData_t()
        for i, v in enumerate(c[:5]):
            d.flFingerCurl[i] = v
        return d

    def getSkeletalBoneData(self, h, space, motion_range, arr):
        b = self.vr.bones.get(self.vr.short(h))
        if b is None:
            raise RuntimeError("VRInputError_NoData")
        for i in range(min(len(arr), len(b))):
            arr[i].position.v[0], arr[i].position.v[1], arr[i].position.v[2] = (float(x) for x in b[i])
            arr[i].position.v[3] = 1.0
        return arr

    def triggerHapticVibrationAction(self, h, start, dur, freq, amp, restrict):
        self.vr.haptics.append((self.vr.short(h), dur, amp))


class FakeCompositor:
    function_table = None   # mirror grabbing is injected separately in tests


class FakeApplications:
    def __init__(self, vr: FakeOpenVR) -> None:
        self.vr = vr

    def isApplicationInstalled(self, key):
        return key in self.vr.installed_apps

    def identifyApplication(self, pid, key):
        if key not in self.vr.installed_apps:
            raise RuntimeError("VRApplicationError_UnknownApplication")
        self.vr.identified.append((pid, key))
        self.vr.call_log.append(("identifyApplication", key))

    def addApplicationManifest(self, path, temporary=False):
        self.vr.app_manifests.append((path, temporary))
        self.vr.call_log.append(("addApplicationManifest", str(path), bool(temporary)))
        assert Path(path).is_absolute(), "app manifest path must be absolute"
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        for app in data.get("applications", []):
            amp = app.get("action_manifest_path")
            if amp:   # like SteamVR: must be absolute, valid JSON, default bindings must load
                assert Path(amp).is_absolute(), f"action_manifest_path not absolute: {amp}"
                am = json.loads(Path(amp).read_text(encoding="utf-8"))
                for b in am.get("default_bindings", []):
                    json.loads((Path(amp).parent / b["binding_url"]).read_text(encoding="utf-8"))
            self.vr.installed_apps.add(app["app_key"])

    def setApplicationAutoLaunch(self, key, on):
        self.vr.autolaunch[key] = bool(on)


class FakeMirror:
    """Stand-in for D3D11Mirror: returns a fixed RGBA image."""

    def __init__(self, image: np.ndarray) -> None:
        self.image = image
        self.grabs = 0

    def grab(self, eye: int = 0) -> np.ndarray:
        self.grabs += 1
        return self.image.copy()

    def close(self) -> None:
        pass
