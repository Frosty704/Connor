"""The VR thread: owns every OpenVR call after attach.

Created by VRService only once `vrserver.exe` is already running. `ovr` is the
pyopenvr module or the test double from connor.vr.mock - nothing here imports
openvr itself. The asyncio side talks to this thread through `call()` / `post()`
(a command queue drained every tick); this thread talks back through the
service's thread-safe hub helpers.

Overlay pixels go through D3D11 textures (IVROverlay::SetOverlayTexture) when a
device is available. SetOverlayRaw is for the few overlays that change only now and
then (RAW_UPLOAD_KEYS), and SteamVR refuses it for good once ~200 uploads have been made
in one process (its memory blocks are never freed), and also when it is called
frequently (VROverlayError_RequestFailed): the first refusal moves every overlay to textures.
"""
from __future__ import annotations

import concurrent.futures
import ctypes
import logging
import os
import queue
import threading
import time
import zlib
from typing import TYPE_CHECKING, Any, Callable

import numpy as np

from .frames import bgra_to_rgba, parse_cnrf
from .gestures import FrameGesture, HoldTimer
from .mathutil import (FollowState, WorldState, front_of_head, inv, m34_to_np, np_to_m34, pose_from_yaw,
                       position, smooth, translation, wrist_params_from_offset, wrist_target_alpha,
                       wrist_transform)
from .projection import (crop_px, fix_pixel_aspect, fov_bounds, frame_from_points, hand_points_from_bones,
                         tan_aspect, tan_rect_from_points, tan_rect_to_world, vertex_from_tip)
from . import render

if TYPE_CHECKING:  # pragma: no cover
    from .service import VRService

log = logging.getLogger(__name__)

APP_KEY = "connor.assistant"
# overlays updated only now and then -> synchronous SetOverlayRaw (never a stale image). SteamVR keeps every raw
# upload's memory block for the life of the process and refuses new ones at about 200 ("201 blocks are already
# outstanding"), so nothing that updates every few seconds belongs here: the caption (~7 uploads a voice turn) is
# on the texture path. The first refusal moves all of these to textures too (VRRuntime.raw_refused).
RAW_UPLOAD_KEYS = {"connor.polaroid", "connor.image", "connor.popup", "connor.toast", "connor.flash"}
# a texture upload of these is sent once more shortly after (Overlay.settle): the synchronous raw upload could not show
# a previous image, and a texture can, if the compositor reads it before the copy is done
SETTLE_KEYS = RAW_UPLOAD_KEYS | {"connor.caption"}
SETTLE_S = 0.15
ACTION_SET = "/actions/connor"
FRAME_SET = "/actions/connor_frame"
BOOL_ACTIONS = ("talk", "frame_mode", "toggle_panel", "stop_speaking", "grab_panel")
# buttons that belong to a module: their edges go to whoever called vr.on_action. SteamVR reads the
# action list once from vr/actions.json, so a new one is a line here and in generate_bindings.py.
MODULE_ACTIONS = ("chatbox_talk",)
HAND_BONES = 31
INVALID_DEVICE = 0xFFFFFFFF
PANEL_MAX_FPS = 30.0
TICK_HZ = 72.0
BRACKETS = ("tl", "tr", "bl", "br")
WRIST_GRAB_RADIUS = 0.15
VF_GRACE_S = 0.25            # keep the viewfinder up through brief detection dropouts
POINT_SMOOTH_TAU = 0.06      # s, EMA on the hand points (viewfinder jitter)
MIRROR_PROBE_AFTER_S = 3.0
PANEL_WATCHDOG_S = 10.0
POPUP_FADE_IN_S = 0.25
POPUP_FADE_OUT_S = 0.45
POPUP_WIDTH_M = 0.40
SUB_IDLE_S = 6.0             # subtitle bar fades out after this long without new speech
SUB_FADE_IN_S = 0.2
SUB_FADE_OUT_S = 0.6
HMD_CHECK_S = 1.0            # how often the headset's activity level is read
HMD_OFF_AFTER_S = 30.0       # idle or in standby this long = taken off (a short pause doesn't count)
FRAME_ASPECT = "hands"         # a hand-frame photo is the rectangle the hands span (not a setting)
# Where the caption and the answer card float is the owner's (VR tab: vr.caption_* and vr.popup_*, with sliders
# and a preview). These are the starting place, the settings' defaults: a test compares them, and at the
# defaults nothing is placed any differently than before the sliders.
CAPTION_WIDTH_M = 0.36       # transcription caption: above the eye line, clear of what hangs below it
CAPTION_TOP_M = 0.25         # its top edge, whichever image it shows: it hangs down from here
CAPTION_DISTANCE_M = 0.85
POPUP_DROP_M = 0.18          # the answer card's centre, below the eye line
POPUP_DISTANCE_M = 0.8
WRIST_IN_VIEW_ALPHA = 0.85   # the wrist panel counts as looked at above this: it shows what a card would
WRIST_AWAY_ALPHA = 0.70      # and as looked away from below this, so a wobble lets nothing go (the fade's floor stops at 50%)
HELD_CARD_MIN_S = POPUP_FADE_IN_S + POPUP_FADE_OUT_S   # with less left a card can't reach full opacity: a flicker for an upload


# --------------------------------------------------------------------------- helpers
def panel_input_event(ovr, ev, size: tuple[int, int], last_xy: tuple[int, int]) -> dict | None:
    """Translate an overlay mouse/scroll VREvent into a `vr.panel.input` payload.

    OpenVR overlay mouse coordinates are in mouse-scale units with the origin at
    the *bottom*-left; the panel page uses top-left, so y is flipped. Scroll dy
    follows the DOM wheel convention (positive = scroll down / content moves up),
    ~100 units per discrete notch."""
    w, h = size
    t = ev.eventType
    kinds = {ovr.VREvent_MouseMove: "move", ovr.VREvent_MouseButtonDown: "down",
             ovr.VREvent_MouseButtonUp: "up"}
    if t in kinds:
        m = ev.data.mouse
        x = min(max(float(m.x), 0.0), w - 1)
        y = min(max(h - float(m.y), 0.0), h - 1)
        button = {1: "left", 2: "right", 4: "middle"}.get(int(m.button), "left")
        return {"kind": kinds[t], "x": int(round(x)), "y": int(round(y)), "button": button, "dx": 0, "dy": 0}
    if t in (ovr.VREvent_ScrollDiscrete, ovr.VREvent_ScrollSmooth):
        s = ev.data.scroll
        return {"kind": "scroll", "x": last_xy[0], "y": last_xy[1], "button": None,
                "dx": int(round(float(s.xdelta) * 100)), "dy": int(round(-float(s.ydelta) * 100)),
                "smooth": t == ovr.VREvent_ScrollSmooth}
    return None


def describe_error(e: BaseException) -> str:
    """pyopenvr's OverlayError has no message (str(e) is ''): name the class, which says what was refused
    (OverlayError_RequestFailed), and the code."""
    out = type(e).__name__
    code = getattr(e, "error_value", None)
    if code is not None:
        out += f" (error {code})"
    return f"{out}: {e}" if str(e) else out


class Overlay:
    """Thin wrapper around one IVROverlay handle.

    Uploads are deduplicated (same pixels -> no upload). A rejected upload backs
    this overlay off exponentially (0.5 s .. 30 s) without affecting the others,
    and after RECREATE_AFTER consecutive failures the overlay is destroyed and
    re-created with all its state (size, transform, visibility, last pixels)."""

    RECREATE_AFTER = 4

    def __init__(self, rt: "VRRuntime", key: str, name: str, width_m: float,
                 interactive: bool = False, sort: int = 0, handle: int | None = None) -> None:
        self.rt, self.api, self.ovr = rt, rt.overlay, rt.ovr
        self.key, self.name, self.sort, self.interactive = key, name, sort, interactive
        self.owned = handle is None                     # dashboard overlays can't be re-created here
        self.h = handle if handle is not None else self.api.createOverlay(key, name)
        self.visible = False
        self.width_m = width_m
        self.alpha = 1.0
        self.color = (1.0, 1.0, 1.0)
        self.mouse_scale: tuple[float, float] | None = None
        self.uploads = 0
        self.failures = 0
        self.recreated = 0
        self._retry_at = 0.0
        self._last_hash: int | None = None
        self._last_px: tuple | None = None              # (array, w, h) for re-upload after recreate
        self._tex = None
        self._settle_ptr: int | None = None             # texture sent, to send once more at _settle_at
        self._settle_at = 0.0
        self._last_tf: tuple | None = None
        self._tf_call: tuple | None = None
        self._apply_props()

    def _apply_props(self) -> None:
        self.api.setOverlayWidthInMeters(self.h, float(self.width_m))
        if self.sort:
            self.api.setOverlaySortOrder(self.h, self.sort)
        if self.interactive:
            self.api.setOverlayInputMethod(self.h, self.ovr.VROverlayInputMethod_Mouse)
            self.api.setOverlayFlag(self.h, self.ovr.VROverlayFlags_SendVRSmoothScrollEvents, True)

    def recreate(self) -> bool:
        """Destroy + re-create this overlay, restoring its state. False if not possible."""
        if not self.owned:
            return False
        log.warning("re-creating overlay %s after %d failed uploads", self.key, self.failures)
        was_visible = self.visible
        try:
            self.api.destroyOverlay(self.h)
        except Exception:
            pass
        if self._tex is not None:
            try:
                self._tex.close()
            except Exception:
                pass
            self._tex = None
        self._settle_ptr = None
        self.h = self.api.createOverlay(self.key, self.name)
        self.recreated += 1
        self._apply_props()
        if self.alpha != 1.0:
            self.api.setOverlayAlpha(self.h, self.alpha)
        if self.color != (1.0, 1.0, 1.0):
            self.api.setOverlayColor(self.h, *self.color)
        if self.mouse_scale:
            v = self.ovr.HmdVector2_t()
            v.v[0], v.v[1] = self.mouse_scale
            self.api.setOverlayMouseScale(self.h, v)
        if self._tf_call:
            self._last_tf = None
            fn, args = self._tf_call
            getattr(self, fn)(*args)
        self.visible = False
        if was_visible:
            self.show()
        self.failures = 0
        self._retry_at = 0.0
        self._last_hash = None
        if self._last_px is not None:
            arr, w, h = self._last_px
            self.set_rgba(arr, w, h)
        return True

    def set_mouse_scale(self, w: float, h: float) -> None:
        if self.mouse_scale != (float(w), float(h)):
            self.mouse_scale = (float(w), float(h))
            v = self.ovr.HmdVector2_t()
            v.v[0], v.v[1] = self.mouse_scale
            self.api.setOverlayMouseScale(self.h, v)

    def set_width(self, width_m: float) -> None:
        if abs(width_m - self.width_m) > 1e-4:
            self.width_m = width_m
            self.api.setOverlayWidthInMeters(self.h, float(width_m))

    def set_alpha(self, a: float) -> None:
        a = float(min(max(a, 0.0), 1.0))
        if abs(a - self.alpha) > 0.004:
            self.alpha = a
            self.api.setOverlayAlpha(self.h, a)

    def set_color(self, r: float, g: float, b: float) -> None:
        c = (round(r, 3), round(g, 3), round(b, 3))
        if c != self.color:
            self.color = c
            self.api.setOverlayColor(self.h, *c)

    def set_rgba(self, rgba: np.ndarray | bytes | bytearray, width: int, height: int) -> bool:
        """Upload RGBA8 pixels. Returns False if skipped (backing off) or rejected;
        the overlay keeps showing its last good image either way."""
        if not isinstance(rgba, np.ndarray):
            rgba = np.frombuffer(bytes(rgba), np.uint8).reshape(int(height), int(width), 4)
        arr = np.ascontiguousarray(rgba, dtype=np.uint8)
        now = self.rt._now or time.monotonic()
        if now < self._retry_at:
            return False
        digest = zlib.crc32(memoryview(arr).cast("B")) ^ (int(width) << 1) ^ (int(height) << 17)
        if digest == self._last_hash:
            return True                                    # unchanged pixels: nothing to upload
        self._last_px = (arr, int(width), int(height))
        self._settle_ptr = None
        try:
            sent = self._upload(arr, int(width), int(height))
        except Exception as e:
            self.failures += 1
            delay = min(30.0, 0.5 * 2 ** (self.failures - 1))
            self._retry_at = now + delay
            log.warning("overlay %s upload rejected (%s); failure %d, retry in %.1fs",
                        self.key, describe_error(e), self.failures, delay)
            if self.failures >= self.RECREATE_AFTER:
                try:
                    self.recreate()
                except Exception:
                    log.exception("re-creating overlay %s failed", self.key)
            return False
        self.uploads += 1
        self.failures = 0
        self._last_hash = digest
        if sent is not None and self.key in SETTLE_KEYS:
            self._settle_ptr, self._settle_at = sent, now + SETTLE_S
        return True

    def _upload(self, arr: np.ndarray, width: int, height: int) -> int | None:
        """-> the texture pointer sent, None for a raw upload. Raises what SteamVR raised."""
        # Rarely-updated overlays (photo preview, image/answer pop-ups, toasts) use the
        # synchronous raw upload: SteamVR copies the pixels during the call, so they can't
        # show a previous image (seen live with the double-buffered shared textures).
        # But SteamVR refuses raw uploads for good at ~200 a process: the first refusal sends
        # that upload, and every raw key from then on, through the texture path.
        raw_first = self.key in RAW_UPLOAD_KEYS and not self.rt.raw_refused
        if self.rt.use_textures and not raw_first:
            ptr = self._upload_texture(arr)
            if ptr is not None:
                return ptr
        if not arr.flags.writeable:                               # ctypes.from_buffer needs a writable buffer
            arr = arr.copy()
        buf = (ctypes.c_ubyte * arr.nbytes).from_buffer(arr)
        try:
            self.api.setOverlayRaw(self.h, buf, width, height, 4)     # 4 = bytes per pixel (RGBA8)
        except Exception as e:
            if self.rt.note_raw_refused(self.key, e) and raw_first:
                ptr = self._upload_texture(arr)
                if ptr is not None:
                    return ptr
            raise
        return None

    def _upload_texture(self, arr: np.ndarray) -> int | None:
        """Upload through this overlay's D3D11 texture pair. None if there is none (and the runtime has
        stopped using textures); raises OverlayError if SteamVR rejects it."""
        tex_ptr = None
        try:
            if self._tex is None:
                self._tex = self.rt.new_texture()
            if self._tex is not None:
                tex_ptr = self._tex.update(arr)
        except Exception:
            # our own D3D11 side failed -> raw uploads for everyone from now on
            log.warning("D3D11 overlay texture failed (%s); falling back to SetOverlayRaw", self.key,
                        exc_info=True)
            self.rt.use_textures = False
        if tex_ptr is not None:
            self._send_texture(tex_ptr)                           # raises OverlayError on rejection
        return tex_ptr

    def _send_texture(self, tex_ptr: int) -> None:
        t = self.ovr.Texture_t()
        t.handle = tex_ptr
        t.eType = self.ovr.TextureType_DirectX
        t.eColorSpace = self.ovr.ColorSpace_Auto
        self.api.setOverlayTexture(self.h, t)

    def settle(self) -> None:
        """Send the texture that went up once more, now that its copy is long done. Nothing follows an
        overlay like a caption's last stage, so if the compositor read the texture early and kept the
        buffer's previous image, this is what puts it right."""
        ptr, self._settle_ptr = self._settle_ptr, None
        if ptr is None or self._tex is None:
            return
        try:
            self._send_texture(ptr)
        except Exception as e:
            log.debug("overlay %s settle upload rejected: %s", self.key, describe_error(e))

    def set_image(self, img) -> bool:
        img = img.convert("RGBA")
        return self.set_rgba(np.asarray(img), img.width, img.height)

    def set_abs(self, M: np.ndarray) -> None:
        key = ("abs", tuple(np.round(M[:3, :].ravel(), 5)))
        if key == self._last_tf:
            return
        self._last_tf = key
        self._tf_call = ("set_abs", (M.copy(),))
        self.api.setOverlayTransformAbsolute(self.h, self.ovr.TrackingUniverseStanding, np_to_m34(self.ovr, M))

    def set_rel(self, device: int, M: np.ndarray) -> None:
        key = ("rel", device, tuple(np.round(M[:3, :].ravel(), 5)))
        if key == self._last_tf:
            return
        self._last_tf = key
        self._tf_call = ("set_rel", (device, M.copy()))
        self.api.setOverlayTransformTrackedDeviceRelative(self.h, device, np_to_m34(self.ovr, M))

    def show(self) -> None:
        if not self.visible:
            self.api.showOverlay(self.h)
            self.visible = True

    def hide(self) -> None:
        if self.visible:
            self.api.hideOverlay(self.h)
            self.visible = False

    def set_visible(self, v: bool) -> None:
        self.show() if v else self.hide()

    def destroy(self) -> None:
        try:
            self.api.destroyOverlay(self.h)
        except Exception:
            log.debug("destroyOverlay %s failed", self.key, exc_info=True)
        if self._tex is not None:
            try:
                self._tex.close()
            except Exception:
                pass
            self._tex = None


# --------------------------------------------------------------------------- runtime
class VRRuntime(threading.Thread):
    def __init__(self, svc: "VRService", ovr, mirror_factory: Callable | None = None,
                 fallback_grab: Callable | None = None, d3d_factory: Callable | None = None,
                 texture_factory: Callable | None = None) -> None:
        super().__init__(name="connor-vr", daemon=True)
        self.svc = svc
        self.ovr = ovr
        self.mirror_factory = mirror_factory
        self.fallback_grab = fallback_grab
        self.d3d_factory = d3d_factory
        self.texture_factory = texture_factory
        self._cmds: "queue.Queue[tuple[Callable, tuple, concurrent.futures.Future | None]]" = queue.Queue()
        self._stop_evt = threading.Event()
        self.connected = False
        self.init_error: BaseException | None = None
        self.quit_by_runtime = False

        self.system = self.overlay = self.input = self.compositor = self.apps = None
        self.d3d = None
        self.use_textures = False
        self.raw_refused = False              # SteamVR refused a SetOverlayRaw: every overlay uses textures from now on
        self.mirror = None
        self.mirror_status = "not probed"
        self.capture_via: str | None = None
        self.grab_via = ""
        self.app_identified = False
        self._bindings_checked = False
        self.bindings_healed: list[str] = []
        self.dash: Overlay | None = None
        self.dash_thumb: int | None = None
        # tracking
        self.hmd: np.ndarray | None = None
        self.hand_index: dict[str, int] = {}
        self.device_poses: dict[int, np.ndarray] = {}
        self.eye_to_head = np.eye(4)
        self.raw = (-1.0, 1.0, -1.0, 1.0)
        self.eye_aspect: float | None = None
        # input
        self.h: dict[str, int] = {}
        self.h_set = self.h_frame_set = 0
        self.src = {"left": 0, "right": 0}
        self.prev: dict[str, bool] = {}
        self.talk_held = False
        self.frame_mode_held = False
        self.capture_pressed = False
        self.summary_type = None
        # gesture / capture
        self.gesture = FrameGesture()
        self.hold = HoldTimer()
        self.frame_layer = False
        self._frame_was_active = False
        self._frame = None                    # (tan_rect, uv_rect, depth)
        self._pts_s: np.ndarray | None = None
        self._points_src = ""
        self._last_gesture_t: float | None = None
        self._vf_shown = False
        self._vf_grace_until = 0.0
        self._vf_center: np.ndarray | None = None
        # panel
        self.panel_mode = "wrist"
        self.panel_shown = True
        self._applied_visible = True
        self.panel_forced = False
        self.panel_size: tuple[int, int] | None = None
        self._panel_rgba: np.ndarray | None = None
        self._panel_ver = 0
        self._panel_uploaded_ver = 0
        self._dash_ver = 0
        self._dash_visible = False
        self._dash_check_at = 0.0
        self._panel_ok_at: float | None = None
        self._panel_frame_at = 0.0
        self._now = 0.0
        self._last_trans_t: float | None = None
        self.popup_follow = FollowState(distance=POPUP_DISTANCE_M, drop=POPUP_DROP_M, trigger_deg=22.0, trigger_dist=0.25)
        self._popup: tuple[float, float] | None = None      # (start, until)
        self._held_card: tuple[Any, float] | None = None    # (image, until), kept while the wrist panel shows it
        self._held_caption: Any = None                      # the newest image hidden by the wrist panel
        self._caption_px: tuple[int, int] | None = None     # the size of the image the caption shows (its place depends on it)
        self._caption_at: tuple | None = None               # (height, distance, size) it was placed with
        self._card_at: tuple | None = None                  # the same for the answer card
        self.sub_follow = FollowState(distance=0.9, drop=0.28, trigger_deg=25.0, trigger_dist=0.3)
        self._sub_shown_at: float | None = None             # subtitle bar: first shown
        self._sub_last: float | None = None                 # ... last new subtitle
        self.last_mouse = (0, 0)
        self.follow = FollowState()
        self.world = WorldState()
        self._wrist_alpha = 1.0
        self._wrist_gaze: float | None = None            # smoothed gaze visibility; None unless the gaze is what places the panel
        self._panel_viewed = False                       # the owner is looking at the wrist panel (see _track_panel_view)
        self._wrist_world: np.ndarray | None = None
        self._wrist_adj: np.ndarray | None = None        # grabbing hand -> panel, while adjusting
        self._wrist_override: np.ndarray | None = None   # controller -> panel, until settings catch up
        self._last_upload = 0.0
        # transients
        self.expire: dict[str, float] = {}
        self.toasts: list[tuple[Any, float]] = []
        self._status_at = 0.0
        self.hmd_worn = True                  # until the headset says otherwise (unknown = worn)
        self._hmd_checked_at = 0.0
        self._hmd_idle_since: float | None = None
        self._connected_at: float | None = None
        self._probed = False
        self._devices_dirty = True
        self._errors = 0
        self._last_err_log = 0.0
        self._upload_err_log = 0.0
        self.overlays: dict[str, Overlay] = {}

    # ------------------------------------------------------------------ thread API
    def call(self, fn: Callable, *args) -> concurrent.futures.Future:
        fut: concurrent.futures.Future = concurrent.futures.Future()
        self._cmds.put((fn, args, fut))
        return fut

    def post(self, fn: Callable, *args) -> None:
        self._cmds.put((fn, args, None))

    def request_stop(self) -> None:
        self._stop_evt.set()

    def new_texture(self):
        if self.texture_factory is not None:
            return self.texture_factory()
        if self.d3d is None:
            return None
        from .mirror import OverlayTexture
        return OverlayTexture(self.d3d)

    def note_upload_error(self, key: str, e: Exception) -> None:
        now = time.monotonic()
        if now - self._upload_err_log > 30.0:
            self._upload_err_log = now
            log.warning("overlay upload for %s rejected by SteamVR: %s", key, describe_error(e))

    def note_raw_refused(self, key: str, e: Exception) -> bool:
        """SteamVR refused a SetOverlayRaw (at ~200 a process it does for good). Remembered for the whole
        process, logged once. -> whether there is a texture path to use instead."""
        if not self.raw_refused:
            self.raw_refused = True
            if self.use_textures:
                log.warning("SteamVR refused a raw upload; using textures for all overlays from now on (%s: %s)",
                            key, describe_error(e))
            else:
                log.warning("SteamVR refused a raw upload and there is no texture path, so overlay uploads "
                            "fail until Connor restarts (%s: %s)", key, describe_error(e))
        return self.use_textures

    # ------------------------------------------------------------------ lifecycle
    def run(self) -> None:
        try:
            self.system = self.ovr.init(self.ovr.VRApplication_Overlay)
        except BaseException as e:  # noqa: BLE001 - report any init failure to the service
            self.init_error = e
            log.warning("OpenVR init failed: %s", e)
            self._fail_pending("OpenVR init failed")
            self.svc._runtime_finished(self)
            return
        try:
            self.setup()
            self.connected = True
            self.svc._runtime_connected(self)
            self._loop()
        except Exception:
            log.exception("VR thread crashed")
        finally:
            self.connected = False
            self.teardown()
            try:
                self.ovr.shutdown()
            except Exception:
                log.exception("openvr shutdown failed")
            self._fail_pending("VR disconnected")
            self.svc._runtime_finished(self)

    def _fail_pending(self, why: str) -> None:
        while True:
            try:
                _, _, fut = self._cmds.get_nowait()
            except queue.Empty:
                return
            if fut and not fut.done():
                fut.set_exception(RuntimeError(why))

    def _register_app(self) -> None:
        """Runtime-only app identity: temporary manifest + IdentifyApplication, BEFORE
        SetActionManifestPath, so SteamVR lists 'Connor' (with our actions and default
        bindings) in Controller Bindings. Nothing persistent, no auto-launch."""
        ovr = self.ovr
        try:
            self.apps = ovr.VRApplications()
        except Exception:
            log.warning("IVRApplications unavailable", exc_info=True)
            return
        try:
            manifest = self.svc.prepare_app_manifest()
            if manifest:
                self.apps.addApplicationManifest(str(manifest), True)       # temporary=True
        except Exception:
            log.warning("temporary app manifest registration failed", exc_info=True)
        try:
            self.apps.identifyApplication(os.getpid(), APP_KEY)
            self.app_identified = True
            log.info("identified as SteamVR app %s (pid %d)", APP_KEY, os.getpid())
        except Exception as e:
            log.warning("IdentifyApplication(%s) failed: %s - bindings will show under a generated app key",
                        APP_KEY, e)

    def setup(self) -> None:
        ovr = self.ovr
        self._register_app()
        self.overlay = ovr.VROverlay()
        try:
            self.compositor = ovr.VRCompositor()
        except Exception:
            log.warning("IVRCompositor unavailable; captures disabled", exc_info=True)
        try:
            self.eye_to_head = m34_to_np(self.system.getEyeToHeadTransform(ovr.Eye_Left))
            self.raw = tuple(self.system.getProjectionRaw(ovr.Eye_Left))
            w, h = self.system.getRecommendedRenderTargetSize()
            self.eye_aspect = (w / h) if h else None
            log.info("left eye: projection raw %s, render target %dx%d",
                     tuple(round(v, 4) for v in self.raw), w, h)
        except Exception:
            log.exception("reading eye parameters failed")
        if self.d3d_factory is not None:
            try:
                self.d3d = self.d3d_factory(self)
                self.use_textures = True
            except Exception:
                log.warning("D3D11 device unavailable - overlays use SetOverlayRaw, captures use the fallback",
                            exc_info=True)
        elif self.texture_factory is not None:
            self.use_textures = True
        if self.use_textures:
            log.info("overlay uploads: textures, with SetOverlayRaw first for the rarely updated ones")
        else:
            log.warning("overlay uploads: no texture path, so every overlay uses SetOverlayRaw, which SteamVR "
                        "stops accepting after ~200 uploads in a process (then a restart is the only cure)")
        self._setup_input()
        s = self.svc.vr_settings()
        self.panel_mode = s.panel_mode
        self.panel_shown = self._applied_visible = bool(s.panel_visible)

        def mk(key: str, name: str, width: float, **kw) -> Overlay:
            self.overlays[key] = Overlay(self, key, name, width, **kw)
            return self.overlays[key]

        # under everything of ours: where they ever meet, a card or the panel stays on top
        mk("connor.caption", "Connor transcription", CAPTION_WIDTH_M, sort=5)   # texture path: ~7 updates a voice turn
        mk("connor.panel", "Connor", s.panel_width_m, interactive=True, sort=10)
        mk("connor.image", "Connor image", 0.6, interactive=True, sort=20)
        mk("connor.polaroid", "Connor capture", 0.16, sort=30)
        mk("connor.popup", "Connor answer", POPUP_WIDTH_M, sort=35)
        mk("connor.subtitles", "Connor subtitles", 0.7, sort=38)   # texture path: updates often
        mk("connor.toast", "Connor notification", 0.30, sort=40)
        for c in BRACKETS:          # four static brackets: textures uploaded once, only moved per frame
            mk(f"connor.vf.{c}", "Connor viewfinder", 0.03, sort=50).set_image(render.bracket(c))
        flash = mk("connor.flash", "Connor flash", 3.0, sort=60)
        flash.set_image(render.flash())
        flash.set_rel(ovr.k_unTrackedDeviceIndex_Hmd, translation(0, 0, -0.4))
        self._setup_dashboard()
        self._pose_arr = (ovr.TrackedDevicePose_t * ovr.k_unMaxTrackedDeviceCount)()
        self._refresh_devices()

    def _setup_dashboard(self) -> None:
        try:
            main, thumb = self.overlay.createDashboardOverlay("connor.dashboard", "Connor")
        except Exception as e:
            log.warning("dashboard overlay not created: %s", e)
            return
        self.dash = Overlay(self, "connor.dashboard", "Connor", 1.6, interactive=True, handle=main)
        self.dash_thumb = thumb
        try:
            icon = self.svc.dashboard_icon_path()
            if icon:
                self.overlay.setOverlayFromFile(thumb, str(icon))
        except Exception:
            log.warning("dashboard thumbnail failed", exc_info=True)

    def _setup_input(self) -> None:
        ovr = self.ovr
        try:
            inp = ovr.VRInput()
            inp.setActionManifestPath(str(self.svc.action_manifest_path))
            self.h_set = inp.getActionSetHandle(ACTION_SET)
            self.h_frame_set = inp.getActionSetHandle(FRAME_SET)
            for n in BOOL_ACTIONS + MODULE_ACTIONS + ("pose_left", "pose_right", "skeleton_left", "skeleton_right"):
                self.h[n] = inp.getActionHandle(f"{ACTION_SET}/in/{n}")
            self.h["capture"] = inp.getActionHandle(f"{FRAME_SET}/in/capture")
            self.h["haptic_left"] = inp.getActionHandle(f"{ACTION_SET}/out/haptic_left")
            self.h["haptic_right"] = inp.getActionHandle(f"{ACTION_SET}/out/haptic_right")
            self.src["left"] = inp.getInputSourceHandle("/user/hand/left")
            self.src["right"] = inp.getInputSourceHandle("/user/hand/right")
            self.input = inp
        except Exception:
            log.exception("SteamVR Input setup failed (no controller actions)")
            self.input = None

    def teardown(self) -> None:
        self._held_card = self._held_caption = None
        for ov in self.overlays.values():
            ov.destroy()
        self.overlays.clear()
        if self.dash is not None:
            self.dash.destroy()
            self.dash = None
        if self.mirror is not None:
            try:
                self.mirror.close()
            except Exception:
                log.debug("mirror close failed", exc_info=True)
            self.mirror = None
        if self.d3d is not None:
            try:
                self.d3d.close()
            except Exception:
                pass
            self.d3d = None

    def _loop(self) -> None:
        period = 1.0 / TICK_HZ
        last = time.monotonic()
        while not self._stop_evt.is_set():
            now = time.monotonic()
            dt, last = now - last, now
            if not self.tick(now, dt):
                break
            self._stop_evt.wait(max(0.0, period - (time.monotonic() - now)))

    def tick(self, now: float, dt: float) -> bool:
        """One frame. Returns False when SteamVR asked us to quit."""
        self._now = now
        if self._connected_at is None:
            self._connected_at = now
        if not self._pump_system_events():
            return False
        for step in (self._run_cmds, self._update_poses, lambda: self._update_input(now),
                     self._pump_overlay_events, lambda: self._update_gesture(now),
                     lambda: self._upload_panel_frame(now), lambda: self._update_panel(dt), self._float_held,
                     lambda: self._update_transients(now), lambda: self._settle_overlays(now),
                     lambda: self._maybe_probe(now),
                     lambda: self._maybe_status(now), lambda: self._maybe_heal_bindings(now)):
            try:
                step()
            except Exception:
                self._errors += 1
                if now - self._last_err_log > 5.0:
                    self._last_err_log = now
                    log.exception("VR tick step failed (%d errors so far)", self._errors)
        return True

    def _settle_overlays(self, now: float) -> None:
        for ov in self.overlays.values():
            if ov._settle_ptr is not None and now >= ov._settle_at:
                ov.settle()

    def _maybe_heal_bindings(self, now: float) -> None:
        """Once, ~5 s after attaching: if SteamVR threw away the user's saved binding as
        'legacy' (resetting it to our default), clear the stale autosave pointer."""
        if self._bindings_checked or not self.app_identified or self._connected_at is None:
            return
        if now - self._connected_at < 5.0:
            return
        self._bindings_checked = True
        from . import bindings_heal
        try:
            healed = bindings_heal.check_and_heal(self.ovr.VRSettings(), APP_KEY, os.getpid())
        except Exception:
            log.warning("binding self-heal check failed", exc_info=True)
            return
        if healed:
            self.bindings_healed = healed

    # ------------------------------------------------------------------ events
    def _pump_system_events(self) -> bool:
        ovr = self.ovr
        ev = ovr.VREvent_t()
        while self.system.pollNextEvent(ev):
            t = ev.eventType
            if t == ovr.VREvent_Quit:
                log.info("SteamVR is quitting - detaching")
                self.quit_by_runtime = True
                try:
                    self.system.acknowledgeQuit_Exiting()
                except Exception:
                    log.debug("acknowledgeQuit_Exiting failed", exc_info=True)
                return False
            if t in (ovr.VREvent_TrackedDeviceActivated, ovr.VREvent_TrackedDeviceDeactivated,
                     ovr.VREvent_TrackedDeviceRoleChanged):
                self._devices_dirty = True
        return True

    def _pump_overlay_events(self) -> None:
        ev = self.ovr.VREvent_t()
        for ov in (self.overlays.get("connor.panel"), self.dash):
            if ov is None:
                continue
            while True:
                ok, _ = self.overlay.pollNextOverlayEvent(ov.h, ev)
                if not ok:
                    break
                if self.panel_size is None:
                    continue
                data = panel_input_event(self.ovr, ev, self.panel_size, self.last_mouse)
                if data:
                    if data["kind"] != "scroll":
                        self.last_mouse = (data["x"], data["y"])
                    self.svc.emit("vr.panel.input", data)
        image = self.overlays.get("connor.image")
        if image is not None:
            while True:
                ok, _ = self.overlay.pollNextOverlayEvent(image.h, ev)
                if not ok:
                    break
                if ev.eventType == self.ovr.VREvent_MouseButtonDown:
                    image.hide()
                    self.expire.pop("connor.image", None)

    def _run_cmds(self) -> None:
        for _ in range(64):
            try:
                fn, args, fut = self._cmds.get_nowait()
            except queue.Empty:
                return
            try:
                r = fn(*args)
                if fut and not fut.done():
                    fut.set_result(r)
            except Exception as e:
                if fut and not fut.done():
                    fut.set_exception(e)
                else:
                    log.exception("VR command %s failed", getattr(fn, "__name__", fn))

    # ------------------------------------------------------------------ tracking
    def _refresh_devices(self) -> None:
        ovr = self.ovr
        for hand, role in (("left", ovr.TrackedControllerRole_LeftHand),
                           ("right", ovr.TrackedControllerRole_RightHand)):
            try:
                idx = int(self.system.getTrackedDeviceIndexForControllerRole(role))
            except Exception:
                idx = INVALID_DEVICE
            if idx == INVALID_DEVICE:
                self.hand_index.pop(hand, None)
            else:
                self.hand_index[hand] = idx
        self._devices_dirty = False

    def _update_poses(self) -> None:
        if self._devices_dirty:
            self._refresh_devices()
            self._status_at = 0.0
        arr = self.system.getDeviceToAbsoluteTrackingPose(self.ovr.TrackingUniverseStanding, 0.0, self._pose_arr)
        self.device_poses.clear()
        for idx in {0, *self.hand_index.values()}:
            p = arr[idx]
            if p.bPoseIsValid:
                self.device_poses[idx] = m34_to_np(p.mDeviceToAbsoluteTracking)
        self.hmd = self.device_poses.get(0)

    def _action_pose(self, name: str) -> np.ndarray | None:
        if not self.input or name not in self.h:
            return None
        try:
            d = self.input.getPoseActionDataRelativeToNow(self.h[name], self.ovr.TrackingUniverseStanding, 0.0,
                                                          self.ovr.k_ulInvalidInputValueHandle)
        except Exception:
            return None
        if not d.bActive or not d.pose.bPoseIsValid:
            return None
        return m34_to_np(d.pose.mDeviceToAbsoluteTracking)

    def hand_pose(self, hand: str) -> np.ndarray | None:
        p = self._action_pose(f"pose_{hand}")
        if p is None and hand in self.hand_index:
            p = self.device_poses.get(self.hand_index[hand])
        return p

    def _curls(self, hand: str) -> list[float] | None:
        if not self.input:
            return None
        h = self.h.get(f"skeleton_{hand}")
        types = [self.summary_type] if self.summary_type is not None else \
            [self.ovr.VRSummaryType_FromDevice, self.ovr.VRSummaryType_FromAnimation]
        for st in types:
            try:
                d = self.input.getSkeletalSummaryData(h, st)
                self.summary_type = st
                return [float(x) for x in d.flFingerCurl]
            except Exception:
                continue
        return None

    def _hand_points(self, hand: str) -> tuple[list[np.ndarray], str]:
        """[L vertex, thumb tip, index tip] from the skeleton, else [vertex, tip] from the
        controller tip pose. The first point is always the L vertex."""
        ovr = self.ovr
        h = self.h.get(f"skeleton_{hand}")
        if self.input and h:
            try:
                root = self._action_pose(f"skeleton_{hand}")
                if root is not None:
                    arr = (ovr.VRBoneTransform_t * HAND_BONES)()
                    self.input.getSkeletalBoneData(h, ovr.VRSkeletalTransformSpace_Model,
                                                   ovr.VRSkeletalMotionRange_WithoutController, arr)
                    pos = np.array([[b.position.v[0], b.position.v[1], b.position.v[2]] for b in arr])
                    if np.any(pos):
                        return hand_points_from_bones(root, pos), "bones"
            except Exception:
                pass
        tip = self.hand_pose(hand)
        if tip is None:
            return [], ""
        return [vertex_from_tip(tip), tip[:3, 3].copy()], "tips"

    # ------------------------------------------------------------------ input
    def _digital(self, name: str, restrict: int | None = None) -> bool:
        h = self.h.get(name)
        if not h:
            return False
        try:
            d = self.input.getDigitalActionData(
                h, self.ovr.k_ulInvalidInputValueHandle if restrict is None else restrict)
        except Exception:
            return False
        return bool(d.bActive and d.bState)

    def _edge(self, key: str, state: bool) -> int:
        prev = self.prev.get(key, False)
        self.prev[key] = state
        return (1 if state and not prev else -1 if prev and not state else 0)

    def _update_input(self, now: float) -> None:
        if not self.input:
            return
        ovr = self.ovr
        n = 2 if self.frame_layer and self.h_frame_set else 1
        sets = (ovr.VRActiveActionSet_t * n)()
        sets[0].ulActionSet = self.h_set
        sets[0].ulRestrictedToDevice = ovr.k_ulInvalidInputValueHandle
        sets[0].nPriority = 0                      # coexist: the game still sees these inputs
        if n == 2:
            sets[1].ulActionSet = self.h_frame_set
            sets[1].ulRestrictedToDevice = ovr.k_ulInvalidInputValueHandle
            # while framing, take the trigger away from the game
            sets[1].nPriority = ovr.k_nActionSetOverlayGlobalPriorityMin
        self.input.updateActionState(sets)

        talk = self._digital("talk")
        e = self._edge("talk", talk)
        self.talk_held = talk
        if e == 1:
            self.svc.on_talk(True)
        elif e == -1:
            self.svc.on_talk(False)
        if self._edge("stop_speaking", self._digital("stop_speaking")) == 1:
            self.svc.voice_call("stop_speaking")
        if self._edge("toggle_panel", self._digital("toggle_panel")) == 1:
            self.panel_shown = not self.panel_shown
            self.haptic(self.svc.vr_settings().panel_hand, 0.015, 0.3)
        for name in MODULE_ACTIONS:
            edge = self._edge(name, self._digital(name))
            if edge:
                self.svc.action_edge(name, edge == 1)
        self.frame_mode_held = self._digital("frame_mode")
        if n == 2 and self._edge("capture", self._digital("capture")) == 1:
            self.capture_pressed = True
        elif n == 1:
            self.prev["capture"] = False
        for hand in ("left", "right"):
            st = self._digital("grab_panel", self.src.get(hand) or None)
            e = self._edge(f"grab_{hand}", st)
            pose = self.hand_pose(hand)
            if self.panel_mode == "world":
                if e == 1 and pose is not None:
                    if self.world.try_grab(hand, pose):
                        self.haptic(hand, 0.02, 0.4)
                elif st and pose is not None:
                    self.world.update(hand, pose)
                elif e == -1:
                    self.world.release(hand)
            elif self.panel_mode == "wrist":
                self._wrist_adjust(hand, st, e, pose)

    def _wrist_adjust(self, hand: str, held: bool, edge: int, pose: np.ndarray | None) -> None:
        """Grab the wrist panel with the OTHER hand and move/rotate it; saved on release."""
        s = self.svc.vr_settings()
        ph = s.panel_hand
        if hand == ph:
            return
        idx = self.hand_index.get(ph)
        ctrl = self.device_poses.get(idx) if idx is not None else None
        if edge == 1:
            if pose is not None and ctrl is not None and self._wrist_world is not None and \
                    np.linalg.norm(position(pose) - position(self._wrist_world)) <= WRIST_GRAB_RADIUS:
                self._wrist_adj = inv(pose) @ self._wrist_world
                self.haptic(hand, 0.02, 0.4)
        elif held and self._wrist_adj is not None:
            if pose is not None and ctrl is not None:
                self._wrist_override = inv(ctrl) @ (pose @ self._wrist_adj)
        elif edge == -1 and self._wrist_adj is not None:
            self._wrist_adj = None
            if self._wrist_override is not None:
                params = wrist_params_from_offset(self._wrist_override, ph)
                log.info("wrist panel moved in VR: %s", params)
                self.svc.save_settings(params)
                self.haptic(hand, 0.02, 0.3)

    def haptic(self, hand: str, duration_s: float, amplitude: float, frequency: float = 160.0) -> None:
        if not self.input:
            return
        hands = ("left", "right") if hand == "both" else (hand,)
        for hd in hands:
            h = self.h.get(f"haptic_{hd}")
            if h:
                try:
                    self.input.triggerHapticVibrationAction(h, 0.0, float(duration_s), float(frequency),
                                                            float(min(max(amplitude, 0.0), 1.0)),
                                                            self.ovr.k_ulInvalidInputValueHandle)
                except Exception:
                    log.debug("haptic failed", exc_info=True)

    # ------------------------------------------------------------------ gesture / capture
    def _rect_in_view(self, rect, slack: float) -> bool:
        L, D, R, U = fov_bounds(self.raw)
        cx, cy = (rect[0] + rect[2]) / 2, (rect[1] + rect[3]) / 2
        sx, sy = slack * (R - L), slack * (U - D)
        return L - sx <= cx <= R + sx and D - sy <= cy <= U + sy

    def _smooth_points(self, pts: np.ndarray, dt: float) -> np.ndarray:
        if self._pts_s is None or self._pts_s.shape != pts.shape:
            self._pts_s = pts.copy()
        else:
            k = 1.0 - np.exp(-max(dt, 0.0) / POINT_SMOOTH_TAU)
            self._pts_s = self._pts_s + (pts - self._pts_s) * k
        return self._pts_s

    def _hide_viewfinder(self) -> None:
        for c in BRACKETS:
            ov = self.overlays.get(f"connor.vf.{c}")
            if ov:
                ov.hide()
        self._vf_shown = False

    def _place_viewfinder(self, frame, progress: float) -> None:
        rect, _, depth = frame
        M, w, h = tan_rect_to_world(rect, depth, self.hmd, self.eye_to_head)
        self._vf_center = position(M)
        b = float(min(max(0.22 * min(w, h), 0.012), 0.05))
        p = min(max(progress, 0.0), 1.0)
        tint = (0.80 + (0.45 - 0.80) * p, 0.90 + (1.0 - 0.90) * p, 0.75 + (0.35 - 0.75) * p)
        for c, (sx, sy) in zip(BRACKETS, ((-1, 1), (1, 1), (-1, -1), (1, -1))):
            ov = self.overlays[f"connor.vf.{c}"]
            C = M.copy()
            C[:3, 3] = M[:3, 3] + M[:3, :3] @ np.array([sx * (w / 2 - b / 2), sy * (h / 2 - b / 2), 0.0])
            ov.set_width(b)
            ov.set_abs(C)
            ov.set_color(*tint)
            ov.show()
        self._vf_shown = True

    def _update_gesture(self, now: float) -> None:
        s = self.svc.vr_settings()
        dt = 0.0 if self._last_gesture_t is None else now - self._last_gesture_t
        self._last_gesture_t = now
        gest = bool(s.gesture_capture) and self.input is not None
        cl = self._curls("left") if gest else None
        cr = self._curls("right") if gest else None
        active = self.gesture.update(cl, cr, now, frame_mode_held=self.frame_mode_held, gesture_enabled=gest)
        frame = None
        verts = None
        if active and self.hmd is not None:
            pl, src_l = self._hand_points("left")
            pr, src_r = self._hand_points("right")
            if pl and pr and np.linalg.norm(pl[0] - pr[0]) >= (0.05 if self._vf_shown else 0.08):
                pts = self._smooth_points(np.array(pl + pr), dt)
                self._points_src = src_l if src_l == src_r else f"{src_l}/{src_r}"
                rr = tan_rect_from_points(pts, self.hmd, self.eye_to_head)
                if rr is not None and self._rect_in_view(rr[0], 0.4 if self._vf_shown else 0.1):
                    frame = frame_from_points(pts, self.hmd, self.eye_to_head, self.raw, mode=FRAME_ASPECT,
                                              inset=float(getattr(s, "frame_inset", 0.12) or 0.0))
                    verts = np.stack([pts[0], pts[len(pl)]])
        if frame is None:
            self.frame_layer = False
            if self._vf_shown and active and now < self._vf_grace_until:
                return                         # brief dropout: keep the viewfinder where it is
            self._hide_viewfinder()
            self.hold.reset()
            self._pts_s = None
            self._frame = None
            self._frame_was_active = False
            self.capture_pressed = False
            return
        self._vf_grace_until = now + VF_GRACE_S
        self.frame_layer = True
        self._frame = frame
        if not self._frame_was_active:
            self.haptic("both", 0.012, 0.25)
            self._frame_was_active = True
        progress, fire = self.hold.update(verts, now, max(0, s.gesture_hold_ms) / 1000.0)
        self._place_viewfinder(frame, progress)
        if fire or self.capture_pressed:
            self.capture_pressed = False
            self._shutter(frame)

    def _grab_eye(self, hide: bool = True) -> np.ndarray | None:
        hidden = []
        if hide:
            for ov in self.overlays.values():
                if ov.visible:
                    ov.hide()
                    hidden.append(ov)
            if hidden:
                time.sleep(0.045)   # let the compositor present ~3 frames without our overlays
        try:
            return self._read_eye()
        finally:
            for ov in hidden:
                if ov.key != "connor.flash" and not ov.key.startswith("connor.vf."):
                    ov.show()

    def _read_eye(self) -> np.ndarray | None:
        img = None
        mirror_err = ""
        if self.mirror is None and self.mirror_factory is not None and self.compositor is not None:
            try:
                self.mirror = self.mirror_factory(self)
            except Exception as e:
                mirror_err = f"mirror init failed: {e}"
                log.exception("D3D11 mirror init failed")
                self.mirror_factory = None
        if self.mirror is not None:
            try:
                img = self.mirror.grab(0)
                self.grab_via = "d3d11_mirror"
                info = getattr(self.mirror, "last_info", {}) or {}
                self.mirror_status = "ok " + ", ".join(f"{k}={v}" for k, v in info.items())
            except Exception as e:
                mirror_err = f"{type(e).__name__}: {e}"
                info = getattr(self.mirror, "last_info", {}) or {}
                self.mirror_status = f"failed: {mirror_err} {info}"
                log.warning("D3D11 mirror grab failed (%s; %s) - trying the VR View window", mirror_err, info)
        elif not mirror_err:
            mirror_err = "no D3D11 mirror (no compositor / device)"
        if img is None and self.fallback_grab is not None:
            img = self.fallback_grab(0)
            self.grab_via = "vr_view_window" if img is not None else ""
        if img is None:
            self.grab_via = ""
            log.warning("could not read the headset view (mirror: %s; VR View window fallback failed)",
                        mirror_err or self.mirror_status)
        self.capture_via = self.grab_via or "failed"
        self._status_at = 0.0
        return img

    def _maybe_probe(self, now: float) -> None:
        """Once per attach: try the mirror texture (no overlay hiding) and log the result."""
        if self._probed or self._connected_at is None or now - self._connected_at < MIRROR_PROBE_AFTER_S:
            return
        self._probed = True
        if self.mirror_factory is None or self.compositor is None:
            self.mirror_status = "unavailable (no compositor / D3D11)"
            log.info("VR mirror probe: %s", self.mirror_status)
            return
        try:
            if self.mirror is None:
                self.mirror = self.mirror_factory(self)
            img = self.mirror.grab(0)
            info = getattr(self.mirror, "last_info", {}) or {}
            self.mirror_status = f"ok {img.shape[1]}x{img.shape[0]} " + ", ".join(f"{k}={v}" for k, v in info.items())
        except Exception as e:
            info = getattr(self.mirror, "last_info", {}) if self.mirror is not None else {}
            self.mirror_status = f"failed: {type(e).__name__}: {e} {info or ''}".strip()
        log.info("VR mirror probe: %s", self.mirror_status)
        self._status_at = 0.0

    def _flash(self) -> None:
        self.overlays["connor.flash"].show()
        self.expire["connor.flash"] = self._now + 0.10

    def _shutter(self, frame) -> None:
        self.gesture.consume()
        self.hold.reset()
        self.frame_layer = False
        self._hide_viewfinder()
        self._pts_s = None
        self.haptic("both", 0.03, 0.7)
        s = self.svc.vr_settings()
        self.svc.emit("vr.shutter", {"source": "vr_frame", "auto_ask": bool(s.capture_auto_ask)})
        sound = getattr(self.svc, "shutter_sound", None)
        if sound is not None:
            sound()
        tan_rect, uv, _ = frame
        img = self._grab_eye(hide=True)
        self._flash()
        if img is None:
            self.cmd_toast("Capture failed", "Couldn't read the headset view.", "error", False)
            return
        H, W = img.shape[:2]
        x0, y0, x1, y1 = crop_px(uv, W, H)
        crop = np.ascontiguousarray(img[y0:y1, x0:x1])
        aspect = tan_aspect(tan_rect)
        crop = np.ascontiguousarray(fix_pixel_aspect(crop, aspect))
        meta = {"uv_rect": [round(v, 4) for v in uv], "tan_rect": [round(v, 4) for v in tan_rect],
                "aspect": round(aspect, 3), "mode": FRAME_ASPECT, "px_box": [x0, y0, x1, y1], "eye": "left",
                "eye_size": [W, H], "raw": [round(v, 4) for v in self.raw], "points": self._points_src,
                "via": self.grab_via}
        log.info("VR hand-frame capture via %s: eye %dx%d, box %s, aspect %.2f (%s, %s) -> %dx%d",
                 self.grab_via, W, H, meta["px_box"], aspect, FRAME_ASPECT, self._points_src,
                 crop.shape[1], crop.shape[0])
        self.svc.captured(crop, "vr_frame", meta, talk_held=self.talk_held)

    # ------------------------------------------------------------------ panel
    def _upload_panel_frame(self, now: float) -> None:
        if self.svc.frame_slot.pending:
            payload = self.svc.frame_slot.take()
            if payload is not None:
                try:
                    fr = parse_cnrf(payload)
                except ValueError as e:
                    log.warning("bad panel frame: %s", e)
                else:
                    self._panel_rgba = bgra_to_rgba(fr.bgra, fr.width, fr.height)
                    self._panel_ver += 1
                    self._panel_frame_at = now
                    if self._panel_ok_at is None:
                        self._panel_ok_at = now
                    if self.panel_size != (fr.width, fr.height):
                        self.panel_size = (fr.width, fr.height)
                        for ov in (self.overlays.get("connor.panel"), self.dash):
                            if ov is not None:
                                ov.set_mouse_scale(fr.width, fr.height)
        if self._panel_rgba is None or now - self._last_upload < 1.0 / PANEL_MAX_FPS:
            return
        w, h = self.panel_size
        panel = self.overlays["connor.panel"]
        if self._panel_uploaded_ver != self._panel_ver:
            if panel.set_rgba(self._panel_rgba, w, h):
                self._panel_uploaded_ver = self._panel_ver
                self._panel_ok_at = now
            self._last_upload = now
            # watchdog: frames keep arriving but nothing got through for 10 s -> fresh overlay
            if self._panel_ok_at is not None and now - self._panel_ok_at > PANEL_WATCHDOG_S \
                    and now - self._panel_frame_at < PANEL_WATCHDOG_S:
                log.warning("panel watchdog: no successful upload for %.0fs - re-creating the panel overlay",
                            now - self._panel_ok_at)
                self._panel_ok_at = now
                try:
                    panel.recreate()
                except Exception:
                    log.exception("panel re-create failed")
        if self.dash is not None:
            if now >= self._dash_check_at:
                self._dash_check_at = now + 0.25
                try:
                    self._dash_visible = bool(self.overlay.isOverlayVisible(self.dash.h))
                except Exception:
                    self._dash_visible = False
            if self._dash_visible and self._dash_ver != self._panel_ver:
                if self.dash.set_rgba(self._panel_rgba, w, h):
                    self._dash_ver = self._panel_ver
                self._last_upload = now

    def _update_panel(self, dt: float) -> None:
        self._place_panel(dt)
        self._track_panel_view()

    def _track_panel_view(self) -> None:
        """Is the wrist panel what the owner is looking at? The page counts its clocks in seconds only
        while it is (each change of text is a whole 5.2 MB frame). It is the caption's and the held
        cards' test (`_wrist_panel_in_view`), but with its own memory: it comes into view above
        WRIST_IN_VIEW_ALPHA and stays until the gaze falls under WRIST_AWAY_ALPHA, so a wobble at the
        edge is not a repaint each way. Only a change is published, with the next status
        (`panel_in_view`), at once. With the fade off, a panel that follows or stays in the world, no
        controller on the hand, no pose for it, or one a toast or a confirmation shows, nothing says
        where the owner is looking, so it is never in view and the clocks stay coarse."""
        above = WRIST_AWAY_ALPHA if self._panel_viewed else WRIST_IN_VIEW_ALPHA
        seen = self.hmd is not None and self._wrist_panel_in_view(above)
        if seen != self._panel_viewed:
            self._panel_viewed = seen
            self._status_at = 0.0

    def _place_panel(self, dt: float) -> None:
        s = self.svc.vr_settings()
        panel = self.overlays["connor.panel"]
        want = (self.panel_shown or self.panel_forced) and self.panel_size is not None
        prev_gaze, self._wrist_gaze = self._wrist_gaze, None     # set again only on the one branch where the gaze places the panel
        if self.hmd is None:
            panel.set_visible(want and self.panel_mode == "world" and self.world.matrix is not None)
            return
        mode = self.panel_mode
        if mode == "wrist":
            hand = s.panel_hand
            idx = self.hand_index.get(hand)
            if idx is None:
                mode = "follow"            # no controller on that hand: fall back
            else:
                off = self._wrist_override if self._wrist_override is not None else wrist_transform(hand, s)
                panel.set_width(float(s.wrist_width_m))
                panel.set_rel(idx, off)
                ctrl = self.device_poses.get(idx)
                self._wrist_world = ctrl @ off if ctrl is not None else None
                gaze = None
                if self.panel_forced or "connor.toast" in self.expire or self._wrist_adj is not None:
                    target = 1.0                       # confirmation / toast / adjusting: fully visible
                elif s.wrist_fade and self._wrist_world is not None:
                    target = gaze = wrist_target_alpha(self.hmd, self._wrist_world, float(s.wrist_fade_min))
                else:
                    target = 1.0                       # no pose for the wrist, or no fade: nothing says where they look
                self._wrist_alpha = smooth(self._wrist_alpha, target, dt)
                if gaze is not None:                   # real gaze only: a forced 1.0 isn't the owner looking
                    self._wrist_gaze = gaze if prev_gaze is None else smooth(prev_gaze, gaze, dt)
                panel.set_alpha(self._wrist_alpha)
                panel.set_visible(want and self._wrist_alpha > 0.02)
                return
        self._wrist_world = None
        panel.set_alpha(1.0)
        panel.set_width(float(s.panel_width_m))
        if mode == "follow":
            panel.set_abs(self.follow.step(self.hmd, dt))
        elif mode == "world":
            if self.world.matrix is None:
                self.world.place_in_front(self.hmd)
            panel.set_abs(self.world.matrix)
        panel.set_visible(want)

    def _wrist_panel_in_view(self, above: float = WRIST_IN_VIEW_ALPHA) -> bool:
        """Is the wrist panel what the owner is reading? Only the gaze says so (`_wrist_gaze`, smoothed).
        Where the panel isn't placed by it (the fade off, a fall back to follow, no pose for the
        controller, forced visible by a toast or a confirmation) nothing says, so it never counts and
        a card or the caption floats as usual. `_wrist_alpha` is the fade's, and 1.0 there for those."""
        if self.panel_mode != "wrist" or not self.svc.vr_settings().wrist_fade or self._wrist_gaze is None:
            return False
        panel = self.overlays.get("connor.panel")
        return panel is not None and panel.visible and self._wrist_gaze > above

    def _float_held(self) -> None:
        """What arrived during a glance at the wrist goes up when they look away. Nothing held: two
        `is None` tests and back, no settings read and no OpenVR call. Held: an expiry test and the
        view test, still no OpenVR call. The image was drawn when it arrived and is uploaded only
        here, at most one a frame. A photo runs inside one step and restores the panel before this
        step can see it hidden, and hides whatever this has already shown."""
        card, caption = self._held_card, self._held_caption
        if card is None and caption is None:
            return
        if card is not None and self._now >= card[1] - HELD_CARD_MIN_S:
            self._held_card = card = None      # its time ran out during the glance: it goes quietly
        if self.hmd is None or self._wrist_panel_in_view(WRIST_AWAY_ALPHA):
            return                             # a tracking dropout hides the panel, but isn't looking away
        if card is not None:
            self._held_card = None
            self._float_card(*card)
        elif caption is not None:
            self._held_caption = None
            self._show_caption(caption)

    # ------------------------------------------------------------------ transients
    def _update_transients(self, now: float) -> None:
        dt = 0.0 if self._last_trans_t is None else now - self._last_trans_t
        self._last_trans_t = now
        if self._popup is not None:
            start, until = self._popup
            ov = self.overlays["connor.popup"]
            if now >= until:
                ov.hide()
                self._popup = None
            else:
                ov.set_alpha(min(1.0, (now - start) / POPUP_FADE_IN_S, (until - now) / POPUP_FADE_OUT_S))
                if self.hmd is not None:
                    ov.set_abs(self.popup_follow.step(self.hmd, dt))
        if self._sub_last is not None:
            ov = self.overlays["connor.subtitles"]
            idle = now - self._sub_last
            if idle >= SUB_IDLE_S + SUB_FADE_OUT_S:
                ov.hide()                                   # silence: fade away, session keeps running
                self._sub_last = self._sub_shown_at = None
            else:
                fade_in = (now - self._sub_shown_at) / SUB_FADE_IN_S if self._sub_shown_at is not None else 1.0
                fade_out = 1.0 - max(0.0, idle - SUB_IDLE_S) / SUB_FADE_OUT_S
                ov.set_alpha(min(1.0, fade_in, fade_out))
                if self.hmd is not None:
                    ov.set_abs(self.sub_follow.step(self.hmd, dt))
        for key, t in list(self.expire.items()):
            if now >= t:
                self.expire.pop(key, None)
                ov = self.overlays.get(key)
                if ov:
                    ov.hide()
        if "connor.toast" not in self.expire and self.toasts:
            img, dur = self.toasts.pop(0)
            ov = self.overlays["connor.toast"]
            ov.set_image(img)
            ov.set_rel(self.ovr.k_unTrackedDeviceIndex_Hmd, translation(0.0, -0.13, -0.75))
            ov.show()
            self.expire["connor.toast"] = now + dur

    def _place_in_front(self, ov: Overlay, distance: float, drop: float = 0.0) -> None:
        if self.hmd is None:
            ov.set_rel(self.ovr.k_unTrackedDeviceIndex_Hmd, translation(0, -drop, -distance))
            return
        pos, yaw = front_of_head(self.hmd, distance, drop)
        ov.set_abs(pose_from_yaw(pos, yaw))

    # ------------------------------------------------------------------ status
    def _maybe_status(self, now: float) -> None:
        self._check_hmd_worn(now)
        if now - self._status_at < 5.0:
            return
        self._status_at = now
        self.svc.publish_status(self.build_status())

    def _check_hmd_worn(self, now: float) -> None:
        """Is the headset on someone's head? SteamVR's activity level (proximity sensor where
        there is one, else movement). Only a level that stays idle or standby for
        HMD_OFF_AFTER_S counts as taken off; an unknown level or a failed read counts as worn.
        Used by the desktop overlay; a change is published at once."""
        if now - self._hmd_checked_at < HMD_CHECK_S:
            return
        self._hmd_checked_at = now
        ovr = self.ovr
        try:
            level = self.system.getTrackedDeviceActivityLevel(ovr.k_unTrackedDeviceIndex_Hmd)
            idle = level in (ovr.k_EDeviceActivityLevel_Idle, ovr.k_EDeviceActivityLevel_Standby,
                             ovr.k_EDeviceActivityLevel_Idle_Timeout)
        except Exception:
            idle = False
        if not idle:
            self._hmd_idle_since = None
        elif self._hmd_idle_since is None:
            self._hmd_idle_since = now
        worn = self._hmd_idle_since is None or now - self._hmd_idle_since < HMD_OFF_AFTER_S
        if worn != self.hmd_worn:
            self.hmd_worn = worn
            self._status_at = 0.0

    def build_status(self) -> dict:
        ovr, sysm = self.ovr, self.system

        def sprop(i, p):
            try:
                return sysm.getStringTrackedDeviceProperty(i, p)
            except Exception:
                return ""

        controllers = []
        for i in range(ovr.k_unMaxTrackedDeviceCount):
            try:
                if sysm.getTrackedDeviceClass(i) != ovr.TrackedDeviceClass_Controller:
                    continue
                if not sysm.isTrackedDeviceConnected(i):
                    continue
                role = sysm.getControllerRoleForTrackedDeviceIndex(i)
            except Exception:
                continue
            try:
                battery = int(round(float(sysm.getFloatTrackedDeviceProperty(
                    i, ovr.Prop_DeviceBatteryPercentage_Float)) * 100))
            except Exception:
                battery = None
            controllers.append({
                "role": {ovr.TrackedControllerRole_LeftHand: "left",
                         ovr.TrackedControllerRole_RightHand: "right"}.get(role, "other"),
                "battery": battery,
                "type": sprop(i, ovr.Prop_ControllerType_String),
                "index": i,
            })
        return {"connected": True, "hmd": sprop(ovr.k_unTrackedDeviceIndex_Hmd, ovr.Prop_ModelNumber_String),
                "hmd_worn": bool(self.hmd_worn),
                "controllers": controllers, "panel_mode": self.panel_mode,
                "panel_visible": bool(self.panel_shown),
                "panel_in_view": bool(self._panel_viewed),
                "capture_via": self.capture_via, "mirror": self.mirror_status,
                "app_identified": self.app_identified, "dashboard": self.dash is not None,
                "overlay_upload": "texture" if self.use_textures else "raw"}

    # ------------------------------------------------------------------ commands (run on the VR thread)
    def cmd_apply_settings(self) -> None:
        s = self.svc.vr_settings()
        if s.panel_mode != self.panel_mode:
            self.cmd_set_panel_mode(s.panel_mode)
        if bool(s.panel_visible) != self._applied_visible:     # don't undo controller toggles
            self._applied_visible = bool(s.panel_visible)
            self.panel_shown = self._applied_visible
        if self._wrist_adj is None:
            self._wrist_override = None                         # settings now hold the adjusted offset
        if not s.popup_cards:
            self._held_card = None
        self._replace_floating(s)
        self._status_at = 0.0

    def _replace_floating(self, s) -> None:
        """The placement sliders (VR tab) act on what is up now, with no restart: a subtitle block or a card
        that shows is placed again with the new numbers, one that doesn't is placed with them when it next
        shows. Only what differs from how it is placed is touched, so another VR setting (the wrist panel's)
        doesn't snap a card to where the head looks now."""
        ov = self.overlays.get("connor.caption")
        if ov is not None and ov.visible and self._caption_px is not None and self._caption_at != self._caption_key(s):
            self._place_caption(ov, s)
        ov = self.overlays.get("connor.popup")
        if ov is not None and self._popup is not None and ov.visible and self._card_at != self._card_key(s):
            self._place_card(ov, s)

    def cmd_set_panel_mode(self, mode: str) -> str:
        self.panel_mode = mode
        self.world.release()
        self._wrist_adj = self._wrist_override = None
        if self.hmd is not None:
            if mode == "follow":
                self.follow.reset(self.hmd)
            elif mode == "world":
                self.world.place_in_front(self.hmd)
        self._status_at = 0.0
        return mode

    def cmd_open_bindings(self, on_desktop: bool = True) -> dict:
        """Ask SteamVR to open its controller binding editor for Connor (on the desktop
        or in the headset). The editor only works inside SteamVR's own web helper, so a
        normal browser shows a blank page - this is the supported way to open it."""
        if not self.input:
            raise RuntimeError("SteamVR input isn't ready yet")
        self.input.openBindingUI(APP_KEY, self.ovr.k_ulInvalidActionSetHandle,
                                 self.ovr.k_ulInvalidInputValueHandle, bool(on_desktop))
        return {"ok": True, "desktop": bool(on_desktop)}

    def cmd_recenter(self) -> bool:
        if self.hmd is None:
            return False
        self.follow.reset(self.hmd)
        self.world.place_in_front(self.hmd)
        return True

    def cmd_panel_visible(self, visible: bool | None) -> bool:
        self.panel_shown = (not self.panel_shown) if visible is None else bool(visible)
        self._status_at = 0.0
        return self.panel_shown

    def cmd_force_panel(self, on: bool) -> None:
        if on and not self.panel_forced:
            if self.hmd is not None and self.panel_mode == "follow":
                self.follow.reset(self.hmd)
            self.haptic("both", 0.05, 0.5)
        self.panel_forced = bool(on)

    def cmd_haptic(self, hand: str, duration_s: float, amplitude: float) -> None:
        self.haptic(hand, duration_s, amplitude)

    def cmd_toast(self, title: str, text: str, level: str, haptic: bool) -> None:
        img = render.toast(title, text, level)
        dur = 9.0 if level == "alarm" else 5.0
        self.toasts = self.toasts[-2:] + [(img, dur)]
        if haptic or level == "alarm":
            self.haptic("both", 0.08 if level == "alarm" else 0.04, 0.6)

    def cmd_popup(self, img, seconds: float) -> bool:
        """Answer pop-up: a rendered card floating ~popup_distance_m in front, lazily
        following the head, fading in/out; a newer card replaces the current one. While the wrist
        panel is in view it shows the card, so this one waits for them to look away. Its time counts
        from now either way. -> whether it's floating now."""
        until = self._now + max(1.0, float(seconds))
        self._held_card = None
        if self._wrist_panel_in_view():
            if self.svc.vr_settings().popup_cards:      # off while it was being drawn: it stops here
                self._held_card = (img, until)
            return False
        return self._float_card(img, until)

    def cmd_popup_replace(self, img) -> bool:
        """The card on show or waiting changed (a timer was cancelled, a stopwatch paused): new picture,
        same place, same time left. One upload if it floats, none if it waits, nothing if it has gone.
        -> whether a floating card changed."""
        if self._held_card is not None:
            self._held_card = (img, self._held_card[1])
            return False
        if self._popup is None:
            return False
        return bool(self.overlays["connor.popup"].set_image(img))

    def _float_card(self, img, until: float) -> bool:
        s = self.svc.vr_settings()
        ov = self.overlays["connor.popup"]
        if not ov.set_image(img):
            return False
        self._place_card(ov, s)
        ov.set_alpha(0.0)
        ov.show()
        self._popup = (self._now, until)
        return True

    @staticmethod
    def _card_key(s) -> tuple:
        return (float(s.popup_height_m), float(s.popup_distance_m), float(s.popup_size_pct))

    def _place_card(self, ov: Overlay, s) -> None:
        """Where the answer card floats: its centre `popup_height_m` above the eye line (below, as a rule),
        `popup_distance_m` in front, `popup_size_pct` of the usual width. It then follows the head lazily."""
        ov.set_width(POPUP_WIDTH_M * (float(s.popup_size_pct) / 100.0))
        self.popup_follow.distance = float(s.popup_distance_m)
        self.popup_follow.drop = -float(s.popup_height_m)
        if self.hmd is not None:
            ov.set_abs(self.popup_follow.reset(self.hmd))
        else:
            ov.set_rel(self.ovr.k_unTrackedDeviceIndex_Hmd, translation(0, float(s.popup_height_m), -float(s.popup_distance_m)))
        self._card_at = self._card_key(s)

    def cmd_subtitle(self, img, width_m: float, distance_m: float) -> bool:
        """Show/update the live subtitle bar (lazy-follow, below eye line)."""
        ov = self.overlays["connor.subtitles"]
        if not ov.set_image(img):
            return False
        ov.set_width(float(width_m))
        self.sub_follow.distance = float(distance_m)
        if self._sub_shown_at is None:                      # (re)appearing: place it in front now
            self._sub_shown_at = self._now
            if self.hmd is not None:
                ov.set_abs(self.sub_follow.reset(self.hmd))
            else:
                ov.set_rel(self.ovr.k_unTrackedDeviceIndex_Hmd, translation(0, -0.28, -float(distance_m)))
            ov.set_alpha(0.0)
        self._sub_last = self._now
        ov.show()
        return True

    def cmd_subtitle_stop(self) -> None:
        """Interpreter stopped: hide immediately."""
        ov = self.overlays.get("connor.subtitles")
        if ov is not None:
            ov.hide()
        self._sub_last = self._sub_shown_at = None

    def cmd_caption(self, img) -> bool:
        """Show or update the transcription caption. Locked to the head, so SteamVR carries it and
        this thread does nothing per frame while it shows: no fade, no follow. It goes on
        `cmd_caption_hide`, not on a timer here. A wrist panel in view already shows the same text,
        the same reason a card waits for it: the newest image is kept for `_float_held`.
        -> whether it's showing now."""
        ov = self.overlays["connor.caption"]
        if self._wrist_panel_in_view():
            log.info("transcription caption: waiting, the wrist panel is in view")
            self._held_caption = img
            ov.hide()
            return False
        self._held_caption = None
        return self._show_caption(img)

    def _show_caption(self, img) -> bool:
        """OpenVR places an overlay by its centre, so the taller image with a reply sits lower and
        the top edge stays where it was."""
        ov = self.overlays["connor.caption"]
        if not ov.set_image(img):
            log.info("transcription caption: not shown, the upload failed")
            ov.hide()                        # what it holds is an older stage: better nothing than a stale one
            return False
        self._caption_px = (img.width, img.height)
        self._place_caption(ov, self.svc.vr_settings())
        if not ov.visible:
            log.info("transcription caption: shown in the headset")
        ov.show()
        return True

    @staticmethod
    def _caption_key(s) -> tuple:
        return (float(s.caption_height_m), float(s.caption_distance_m), float(s.caption_size_pct))

    def _place_caption(self, ov: Overlay, s) -> None:
        """The block hangs from its top edge, `caption_height_m` above the eye line, at `caption_distance_m`,
        `caption_size_pct` of the usual width; OpenVR places the centre, so the centre follows the image's
        height. Head-locked: SteamVR carries it from here."""
        if self._caption_px is None:
            return
        w, h = self._caption_px
        width = CAPTION_WIDTH_M * (float(s.caption_size_pct) / 100.0)
        ov.set_width(width)
        up = float(s.caption_height_m) - width * h / w / 2
        ov.set_rel(self.ovr.k_unTrackedDeviceIndex_Hmd, translation(0, up, -float(s.caption_distance_m)))
        self._caption_at = self._caption_key(s)

    def cmd_caption_sent(self, img) -> bool:
        """`cmd_caption` for a caller that must know the image got here: False only when the upload
        failed. One kept for the wrist panel's look-away counts, it is on its way."""
        return self.cmd_caption(img) or self._held_caption is not None

    def cmd_caption_hide(self) -> None:
        self._held_caption = None
        self.overlays["connor.caption"].hide()

    def cmd_show_image(self, img, caption: str, seconds: float) -> None:
        ov = self.overlays["connor.image"]
        pic = render.caption_image(img, caption)
        ov.set_image(pic)
        ov.set_width(0.6 if pic.width >= pic.height else 0.6 * pic.width / pic.height)
        self._place_in_front(ov, 1.0, 0.0)
        ov.show()
        self.expire["connor.image"] = self._now + seconds

    def cmd_polaroid(self, img) -> None:
        ov = self.overlays["connor.polaroid"]
        ov.set_image(render.polaroid(img))
        if self._vf_center is not None and self.hmd is not None:
            M = np.eye(4)
            M[:3, :3] = self.hmd[:3, :3]
            M[:3, 3] = self._vf_center + self.hmd[:3, :3] @ np.array([0.0, -0.05, 0.05])
            ov.set_abs(M)
        else:
            self._place_in_front(ov, 0.6, 0.1)
        ov.show()
        self.expire["connor.polaroid"] = self._now + 4.0

    def cmd_capture_full(self) -> tuple[np.ndarray, dict]:
        img = self._grab_eye(hide=True)
        if img is None:
            raise RuntimeError("couldn't read the headset view (mirror texture and VR View window both failed)")
        self._flash()
        log.info("VR full-view capture via %s: %dx%d", self.grab_via, img.shape[1], img.shape[0])
        return img, {"eye": "left", "eye_size": [img.shape[1], img.shape[0]], "via": self.grab_via}

    def cmd_register_autolaunch(self, manifest_path: str, enable: bool) -> dict:
        apps = self.apps or self.ovr.VRApplications()
        apps.addApplicationManifest(str(manifest_path), False)
        apps.setApplicationAutoLaunch(APP_KEY, bool(enable))
        try:
            apps.identifyApplication(os.getpid(), APP_KEY)
        except Exception:
            log.debug("identifyApplication failed", exc_info=True)
        return {"installed": bool(apps.isApplicationInstalled(APP_KEY)), "autolaunch": bool(enable)}

    def cmd_status(self) -> dict:
        return self.build_status()
