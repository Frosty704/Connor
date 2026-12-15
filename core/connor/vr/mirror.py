"""Read the compositor's per-eye mirror image via IVRCompositor::GetMirrorTextureD3D11.

Minimal Direct3D 11 through raw ctypes COM vtable calls (no extra packages).
Vtable indices are taken from d3d11.h / dxgi.h declaration order; each one is
commented. Order: IUnknown(0 QueryInterface, 1 AddRef, 2 Release) first.

IMPORTANT pyopenvr bug: `IVRCompositor.getMirrorTextureD3D11(eye, dev)` wraps
the device pointer in byref() (passing a pointer-to-pointer) and
`releaseMirrorTextureD3D11` does the same with the SRV. We therefore call the raw
function table entries directly:
    getMirrorTextureD3D11(EVREye, void* pD3D11DeviceOrResource, void** ppSRV)
    releaseMirrorTextureD3D11(void* pSRV)

Only ever called from the VR thread while attached to a running SteamVR.
Pixel-format conversion (`convert_pixels`) is pure numpy and unit-tested.
"""
from __future__ import annotations

import ctypes
import logging
from ctypes import POINTER, Structure, byref, c_int, c_uint, c_void_p, wintypes

import numpy as np

log = logging.getLogger(__name__)

# DXGI_FORMAT values (dxgiformat.h)
DXGI_R32G32B32A32_TYPELESS, DXGI_R32G32B32A32_FLOAT = 1, 2
DXGI_R16G16B16A16_TYPELESS, DXGI_R16G16B16A16_FLOAT = 9, 10
DXGI_R10G10B10A2_TYPELESS, DXGI_R10G10B10A2_UNORM = 23, 24
DXGI_R8G8B8A8_TYPELESS, DXGI_R8G8B8A8_UNORM, DXGI_R8G8B8A8_UNORM_SRGB = 27, 28, 29
DXGI_B8G8R8A8_UNORM, DXGI_B8G8R8X8_UNORM = 87, 88
DXGI_B8G8R8A8_TYPELESS, DXGI_B8G8R8A8_UNORM_SRGB = 90, 91
DXGI_B8G8R8X8_TYPELESS, DXGI_B8G8R8X8_UNORM_SRGB = 92, 93

RGBA8 = {DXGI_R8G8B8A8_TYPELESS, DXGI_R8G8B8A8_UNORM, DXGI_R8G8B8A8_UNORM_SRGB}
BGRA8 = {DXGI_B8G8R8A8_UNORM, DXGI_B8G8R8A8_TYPELESS, DXGI_B8G8R8A8_UNORM_SRGB}
BGRX8 = {DXGI_B8G8R8X8_UNORM, DXGI_B8G8R8X8_TYPELESS, DXGI_B8G8R8X8_UNORM_SRGB}
RGB10A2 = {DXGI_R10G10B10A2_TYPELESS, DXGI_R10G10B10A2_UNORM}
RGBA16F = {DXGI_R16G16B16A16_TYPELESS, DXGI_R16G16B16A16_FLOAT}
RGBA32F = {DXGI_R32G32B32A32_TYPELESS, DXGI_R32G32B32A32_FLOAT}


def bytes_per_pixel(fmt: int) -> int:
    if fmt in RGBA8 | BGRA8 | BGRX8 | RGB10A2:
        return 4
    if fmt in RGBA16F:
        return 8
    if fmt in RGBA32F:
        return 16
    raise MirrorError(f"unsupported DXGI format {fmt}")


def _linear_to_srgb8(x: np.ndarray) -> np.ndarray:
    x = np.clip(np.nan_to_num(x.astype(np.float32)), 0.0, 1.0)
    y = np.where(x <= 0.0031308, x * 12.92, 1.055 * np.power(x, 1 / 2.4) - 0.055)
    return np.clip(y * 255.0 + 0.5, 0, 255).astype(np.uint8)


def convert_pixels(raw: np.ndarray, width: int, height: int, fmt: int) -> np.ndarray:
    """raw: uint8 array (height, >= width*bpp) of tightly row-cropped texture rows.
    Returns RGBA uint8 (H, W, 4). sRGB-typed 8-bit data is already gamma encoded
    and passes through; float formats are treated as linear and encoded to sRGB;
    R10G10B10A2 is treated as already display-encoded. Alpha is forced opaque
    (compositor alpha is meaningless for a photo)."""
    bpp = bytes_per_pixel(fmt)
    rows = np.ascontiguousarray(raw[:height, : width * bpp])
    out = np.empty((height, width, 4), np.uint8)
    if fmt in RGBA8:
        px = rows.reshape(height, width, 4)
        out[..., :3] = px[..., :3]
    elif fmt in BGRA8 | BGRX8:
        px = rows.reshape(height, width, 4)
        out[..., 0], out[..., 1], out[..., 2] = px[..., 2], px[..., 1], px[..., 0]
    elif fmt in RGB10A2:
        v = rows.view("<u4").reshape(height, width)
        for i, shift in enumerate((0, 10, 20)):
            out[..., i] = (((v >> shift) & 0x3FF).astype(np.uint32) * 255 + 511) // 1023
    elif fmt in RGBA16F:
        f = rows.view("<f2").reshape(height, width, 4)
        out[..., :3] = _linear_to_srgb8(f[..., :3])
    elif fmt in RGBA32F:
        f = rows.view("<f4").reshape(height, width, 4)
        out[..., :3] = _linear_to_srgb8(f[..., :3])
    out[..., 3] = 255
    return out


def split_eye(img: np.ndarray, eye: int, per_eye_aspect: float | None) -> np.ndarray:
    """Some runtimes hand back both eyes side by side in one mirror texture.
    If the texture is ~2x wider than one eye's aspect, keep the requested half."""
    h, w = img.shape[:2]
    if not per_eye_aspect or h == 0:
        return img
    aspect = w / h
    if abs(aspect / (2 * per_eye_aspect) - 1.0) < 0.15:
        half = w // 2
        return img[:, :half] if eye == 0 else img[:, half:half * 2]
    return img


class MirrorError(RuntimeError):
    pass


# --------------------------------------------------------------------------- D3D11 / COM
class GUID(Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8)]

    @classmethod
    def parse(cls, s: str) -> "GUID":
        import uuid
        u = uuid.UUID(s)
        g = cls()
        g.Data1, g.Data2, g.Data3 = u.fields[0], u.fields[1], u.fields[2]
        for i, b in enumerate(u.bytes[8:]):
            g.Data4[i] = b
        return g


IID_IDXGIFactory1 = GUID.parse("770aae78-f26f-4dba-a829-253c83d1b387")
IID_ID3D11Texture2D = GUID.parse("6f15aaf2-d208-4e89-9ab4-489535d34f9c")


class DXGI_SAMPLE_DESC(Structure):
    _fields_ = [("Count", c_uint), ("Quality", c_uint)]


class D3D11_TEXTURE2D_DESC(Structure):
    _fields_ = [("Width", c_uint), ("Height", c_uint), ("MipLevels", c_uint), ("ArraySize", c_uint),
                ("Format", c_uint), ("SampleDesc", DXGI_SAMPLE_DESC), ("Usage", c_uint),
                ("BindFlags", c_uint), ("CPUAccessFlags", c_uint), ("MiscFlags", c_uint)]


class D3D11_MAPPED_SUBRESOURCE(Structure):
    _fields_ = [("pData", c_void_p), ("RowPitch", c_uint), ("DepthPitch", c_uint)]


D3D_DRIVER_TYPE_UNKNOWN = 0
D3D_DRIVER_TYPE_HARDWARE = 1
D3D11_CREATE_DEVICE_BGRA_SUPPORT = 0x20
D3D11_SDK_VERSION = 7
D3D11_USAGE_STAGING = 3
D3D11_CPU_ACCESS_READ = 0x20000
D3D11_MAP_READ = 1

HRESULT = ctypes.c_long

# ---- vtable indices (declaration order in the SDK headers) ----
# IUnknown
VT_QUERYINTERFACE = 0
VT_RELEASE = 2
# IDXGIFactory: IUnknown(0-2), IDXGIObject: 3 SetPrivateData, 4 SetPrivateDataInterface,
#   5 GetPrivateData, 6 GetParent; IDXGIFactory: 7 EnumAdapters
VT_DXGIFACTORY_ENUMADAPTERS = 7
# ID3D11Device: IUnknown(0-2), 3 CreateBuffer, 4 CreateTexture1D, 5 CreateTexture2D
VT_DEVICE_CREATETEXTURE2D = 5
# ID3D11DeviceContext: IUnknown(0-2), ID3D11DeviceChild: 3 GetDevice, 4 GetPrivateData,
#   5 SetPrivateData, 6 SetPrivateDataInterface; then 7 VSSetConstantBuffers,
#   8 PSSetShaderResources, 9 PSSetShader, 10 PSSetSamplers, 11 VSSetShader,
#   12 DrawIndexed, 13 Draw, 14 Map, 15 Unmap, ... 46 CopySubresourceRegion,
#   47 CopyResource, ... 111 Flush
VT_CTX_MAP = 14
VT_CTX_UNMAP = 15
VT_CTX_COPYSUBRESOURCEREGION = 46
VT_CTX_FLUSH = 111
# ID3D11View (base of ID3D11ShaderResourceView): IUnknown(0-2), DeviceChild(3-6), 7 GetResource
VT_VIEW_GETRESOURCE = 7
# ID3D11Texture2D: IUnknown(0-2), DeviceChild(3-6), ID3D11Resource: 7 GetType,
#   8 SetEvictionPriority, 9 GetEvictionPriority; ID3D11Texture2D: 10 GetDesc
VT_TEX2D_GETDESC = 10


def _vcall(obj: int, index: int, restype, *argtypes):
    """Return a callable for vtable slot `index` of COM object pointer `obj`."""
    if not obj:
        raise MirrorError("null COM pointer")
    vtbl = ctypes.cast(ctypes.cast(c_void_p(obj), POINTER(c_void_p))[0], POINTER(c_void_p))
    proto = ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)
    fn = proto(vtbl[index])
    return lambda *args: fn(c_void_p(obj), *args)


def _release(obj: int | None) -> None:
    if obj:
        try:
            _vcall(obj, VT_RELEASE, c_uint)()
        except Exception:
            log.exception("COM Release failed")


def _check(hr: int, what: str) -> None:
    if hr < 0:
        raise MirrorError(f"{what} failed: HRESULT 0x{hr & 0xFFFFFFFF:08X}")


class DXGI_ADAPTER_DESC(Structure):
    _fields_ = [("Description", ctypes.c_wchar * 128), ("VendorId", c_uint), ("DeviceId", c_uint),
                ("SubSysId", c_uint), ("Revision", c_uint), ("DedicatedVideoMemory", ctypes.c_size_t),
                ("DedicatedSystemMemory", ctypes.c_size_t), ("SharedSystemMemory", ctypes.c_size_t),
                ("AdapterLuid", ctypes.c_int64)]


class D3D11_SUBRESOURCE_DATA(Structure):
    _fields_ = [("pSysMem", c_void_p), ("SysMemPitch", c_uint), ("SysMemSlicePitch", c_uint)]


# IDXGIAdapter: IUnknown(0-2), IDXGIObject(3-6), 7 EnumOutputs, 8 GetDesc
VT_DXGIADAPTER_GETDESC = 8
# ID3D11DeviceContext (see above): 48 UpdateSubresource, 110 ClearState, 111 Flush,
#   112 GetType, 113 GetContextFlags
VT_CTX_UPDATESUBRESOURCE = 48
# ID3D11Device: ... 20 CreateBlendState, 21 CreateDepthStencilState, 22 CreateRasterizerState,
#   23 CreateSamplerState, 24 CreateQuery
VT_DEVICE_CREATEQUERY = 24
# ID3D11DeviceContext: ... 25 VSSetShaderResources, 26 VSSetSamplers, 27 Begin, 28 End, 29 GetData
VT_CTX_END = 28
VT_CTX_GETDATA = 29
D3D11_QUERY_EVENT = 0
S_OK, S_FALSE = 0, 1
VT_CTX_GETTYPE = 112
VT_CTX_GETCONTEXTFLAGS = 113
D3D11_USAGE_DEFAULT = 0
D3D11_BIND_SHADER_RESOURCE = 0x8
D3D11_RESOURCE_MISC_SHARED = 0x2


class D3D11_QUERY_DESC(Structure):
    _fields_ = [("Query", c_uint), ("MiscFlags", c_uint)]


class D3D11Device:
    """One D3D11 device + immediate context on the adapter SteamVR renders with
    (IVRSystem::GetDXGIOutputInfo -> IDXGIFactory1::EnumAdapters -> D3D11CreateDevice
    with D3D_DRIVER_TYPE_UNKNOWN). Shared by the mirror reader and the overlay
    texture uploader. Use from one thread only (the VR thread)."""

    def __init__(self, system=None) -> None:
        self.system = system
        self.device: int | None = None
        self.context: int | None = None
        self.adapter_index: int = -1
        self.adapter_name: str = ""
        self._query: int | None = None

    def _adapter(self) -> int | None:
        try:
            idx = int(self.system.getDXGIOutputInfo())
        except Exception:
            idx = -1
        self.adapter_index = idx
        if idx < 0:
            return None
        dxgi = ctypes.WinDLL("dxgi")
        factory = c_void_p()
        dxgi.CreateDXGIFactory1.restype = HRESULT
        dxgi.CreateDXGIFactory1.argtypes = [POINTER(GUID), POINTER(c_void_p)]
        if dxgi.CreateDXGIFactory1(byref(IID_IDXGIFactory1), byref(factory)) < 0 or not factory.value:
            return None
        try:
            adapter = c_void_p()
            hr = _vcall(factory.value, VT_DXGIFACTORY_ENUMADAPTERS, HRESULT, c_uint, POINTER(c_void_p))(
                c_uint(idx), byref(adapter))
            if hr < 0 or not adapter.value:
                return None
            try:
                desc = DXGI_ADAPTER_DESC()
                if _vcall(adapter.value, VT_DXGIADAPTER_GETDESC, HRESULT, POINTER(DXGI_ADAPTER_DESC))(byref(desc)) >= 0:
                    self.adapter_name = desc.Description
            except Exception:
                pass
            return adapter.value
        finally:
            _release(factory.value)

    def ensure(self) -> None:
        if self.device:
            return
        d3d11 = ctypes.WinDLL("d3d11")
        fn = d3d11.D3D11CreateDevice
        fn.restype = HRESULT
        fn.argtypes = [c_void_p, c_int, c_void_p, c_uint, c_void_p, c_uint, c_uint,
                       POINTER(c_void_p), POINTER(c_int), POINTER(c_void_p)]
        adapter = None
        try:
            adapter = self._adapter()
        except Exception:
            log.debug("adapter lookup failed; using default adapter", exc_info=True)
        dev, ctx, level = c_void_p(), c_void_p(), c_int()
        driver = D3D_DRIVER_TYPE_UNKNOWN if adapter else D3D_DRIVER_TYPE_HARDWARE
        try:
            hr = fn(c_void_p(adapter) if adapter else None, driver, None, D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                    None, 0, D3D11_SDK_VERSION, byref(dev), byref(level), byref(ctx))
        finally:
            _release(adapter)
        _check(hr, "D3D11CreateDevice")
        self.device, self.context = dev.value, ctx.value
        log.info("D3D11 device created on SteamVR adapter #%d %r (feature level 0x%x)%s",
                 self.adapter_index, self.adapter_name, level.value,
                 "" if adapter else " - DEFAULT adapter (GetDXGIOutputInfo gave no adapter)")

    def flush(self) -> None:
        if self.context:
            _vcall(self.context, VT_CTX_FLUSH, None)()

    def wait_gpu(self, timeout_s: float = 0.05) -> bool:
        """Block until all GPU work submitted so far has finished (D3D11_QUERY_EVENT:
        End + Flush, then spin on GetData). Needed before handing a texture to SteamVR:
        Flush alone only submits, and the compositor reads the shared texture right away
        (it would see the buffer's previous contents). False on timeout."""
        import time as _time
        if self._query is None:
            desc = D3D11_QUERY_DESC(D3D11_QUERY_EVENT, 0)
            q = c_void_p()
            _check(_vcall(self.device, VT_DEVICE_CREATEQUERY, HRESULT, POINTER(D3D11_QUERY_DESC),
                          POINTER(c_void_p))(byref(desc), byref(q)), "CreateQuery(EVENT)")
            self._query = q.value
        _vcall(self.context, VT_CTX_END, None, c_void_p)(c_void_p(self._query))
        self.flush()
        done = ctypes.c_int(0)                       # BOOL
        get = _vcall(self.context, VT_CTX_GETDATA, HRESULT, c_void_p, c_void_p, c_uint, c_uint)
        deadline = _time.perf_counter() + timeout_s
        spins = 0
        while True:
            hr = get(c_void_p(self._query), byref(done), ctypes.sizeof(done), 0)
            if hr < 0:
                raise MirrorError(f"GetData(query) failed: HRESULT 0x{hr & 0xFFFFFFFF:08X}")
            if hr == S_OK and done.value:
                return True
            if _time.perf_counter() > deadline:
                log.warning("GPU upload not finished after %.0f ms", timeout_s * 1000)
                return False
            spins += 1
            if spins > 20:
                _time.sleep(0.0005)

    def close(self) -> None:
        _release(self._query)
        self._query = None
        _release(self.context)
        _release(self.device)
        self.context = self.device = None


class D3D11Mirror:
    """Copies the compositor's mirror texture for an eye to CPU memory."""

    def __init__(self, system, compositor, eye_aspect: float | None = None, dev: D3D11Device | None = None) -> None:
        self.system = system
        self.compositor = compositor
        self.eye_aspect = eye_aspect
        self.dev = dev or D3D11Device(system)
        self._own_dev = dev is None
        self.last_info: dict = {}

    # backwards-compatible accessors
    @property
    def device(self):
        return self.dev.device

    @property
    def context(self):
        return self.dev.context

    def _adapter(self):
        return self.dev._adapter()

    def _ensure_device(self) -> None:
        self.dev.ensure()

    def close(self) -> None:
        if self._own_dev:
            self.dev.close()

    # -- capture ---------------------------------------------------------------
    # SteamVR only refreshes the shared mirror texture while a client holds it. Copying
    # right after GetMirrorTextureD3D11 returns whatever it held when the LAST client let
    # go - i.e. our previous capture (seen live: every photo was the one before). So hold
    # it for a few compositor frames before copying.
    SETTLE_S = 0.08

    def grab(self, eye: int = 0, settle_s: float | None = None) -> np.ndarray:
        """Return the eye's undistorted composited image as RGBA uint8 (H, W, 4)."""
        self._ensure_device()
        ft = self.compositor.function_table
        srv = c_void_p()
        err = ft.getMirrorTextureD3D11(eye, c_void_p(self.device), byref(srv))
        if err != 0 or not srv.value:
            self.last_info = {"error": f"GetMirrorTextureD3D11 error {err}" + ("" if srv.value else " (null SRV)"),
                              "adapter": self.dev.adapter_name, "adapter_index": self.dev.adapter_index}
            raise MirrorError(self.last_info["error"])
        try:
            wait = self.SETTLE_S if settle_s is None else settle_s
            if wait > 0:
                self._wait_frames(wait)
            img = self.read_srv(srv.value)
        finally:
            try:
                ft.releaseMirrorTextureD3D11(srv)
            except Exception:
                log.exception("releaseMirrorTextureD3D11 failed")
        out = split_eye(img, eye, self.eye_aspect)
        self.last_info["split_sbs"] = out.shape[1] != img.shape[1]
        self.last_info["adapter"] = self.dev.adapter_name
        return out

    def _wait_frames(self, seconds: float, frames: int = 3) -> None:
        """Wait until the compositor has presented `frames` new frames (frame index from
        GetFrameTiming), capped at `seconds`; plain sleep if timing isn't available."""
        import time as _t
        deadline = _t.monotonic() + seconds
        start = self._frame_index()
        if start is None:
            _t.sleep(seconds)
            return
        while _t.monotonic() < deadline:
            idx = self._frame_index()
            if idx is not None and idx - start >= frames:
                return
            _t.sleep(0.004)

    def _frame_index(self) -> int | None:
        # pyopenvr's getFrameTiming wrapper doesn't set m_nSize (required), so call the
        # function table directly with the size filled in.
        try:
            import ctypes

            import openvr
            timing = openvr.Compositor_FrameTiming()
            timing.m_nSize = ctypes.sizeof(openvr.Compositor_FrameTiming)
            ok = self.compositor.function_table.getFrameTiming(byref(timing), 0)
            return int(timing.m_nFrameIndex) if ok else None
        except Exception:
            return None

    def read_srv(self, srv: int) -> np.ndarray:
        """Copy the texture behind an ID3D11ShaderResourceView to CPU memory (RGBA uint8)."""
        self._ensure_device()
        resource = texture = staging = None
        try:
            res = c_void_p()
            _vcall(srv, VT_VIEW_GETRESOURCE, None, POINTER(c_void_p))(byref(res))   # AddRefs
            resource = res.value
            tex = c_void_p()
            _check(_vcall(resource, VT_QUERYINTERFACE, HRESULT, POINTER(GUID), POINTER(c_void_p))(
                byref(IID_ID3D11Texture2D), byref(tex)), "QueryInterface(ID3D11Texture2D)")
            texture = tex.value
            desc = D3D11_TEXTURE2D_DESC()
            _vcall(texture, VT_TEX2D_GETDESC, None, POINTER(D3D11_TEXTURE2D_DESC))(byref(desc))
            w, h, fmt = desc.Width, desc.Height, desc.Format
            self.last_info = {"format": fmt, "size": [w, h], "array": desc.ArraySize, "mips": desc.MipLevels,
                              "samples": desc.SampleDesc.Count}
            bpp = bytes_per_pixel(fmt)
            if desc.SampleDesc.Count > 1:
                raise MirrorError("multisampled mirror texture not supported")

            sd = D3D11_TEXTURE2D_DESC()
            sd.Width, sd.Height, sd.MipLevels, sd.ArraySize, sd.Format = w, h, 1, 1, fmt
            sd.SampleDesc.Count, sd.SampleDesc.Quality = 1, 0
            sd.Usage, sd.BindFlags, sd.CPUAccessFlags, sd.MiscFlags = D3D11_USAGE_STAGING, 0, D3D11_CPU_ACCESS_READ, 0
            st = c_void_p()
            _check(_vcall(self.device, VT_DEVICE_CREATETEXTURE2D, HRESULT,
                          POINTER(D3D11_TEXTURE2D_DESC), c_void_p, POINTER(c_void_p))(
                byref(sd), None, byref(st)), "CreateTexture2D(staging)")
            staging = st.value

            # CopySubresourceRegion(dst, DstSubresource, DstX, DstY, DstZ, src, SrcSubresource, pSrcBox)
            _vcall(self.context, VT_CTX_COPYSUBRESOURCEREGION, None,
                   c_void_p, c_uint, c_uint, c_uint, c_uint, c_void_p, c_uint, c_void_p)(
                c_void_p(staging), 0, 0, 0, 0, c_void_p(texture), 0, None)

            mapped = D3D11_MAPPED_SUBRESOURCE()
            # Map(resource, Subresource, MapType, MapFlags, pMapped) - blocks until the copy is done
            _check(_vcall(self.context, VT_CTX_MAP, HRESULT, c_void_p, c_uint, c_uint, c_uint,
                          POINTER(D3D11_MAPPED_SUBRESOURCE))(
                c_void_p(staging), 0, D3D11_MAP_READ, 0, byref(mapped)), "Map")
            try:
                pitch = mapped.RowPitch
                if pitch < w * bpp:
                    raise MirrorError(f"row pitch {pitch} < {w * bpp}")
                buf = ctypes.string_at(mapped.pData, pitch * h)
            finally:
                _vcall(self.context, VT_CTX_UNMAP, None, c_void_p, c_uint)(c_void_p(staging), 0)
            raw = np.frombuffer(buf, np.uint8).reshape(h, pitch)
            return convert_pixels(raw, w, h, fmt)
        finally:
            _release(staging)
            _release(texture)
            _release(resource)


class OverlayTexture:
    """Double-buffered RGBA8 D3D11 texture for one overlay (IVROverlay::SetOverlayTexture).

    Replaces SetOverlayRaw, which SteamVR rejects with VROverlayError_RequestFailed
    once it is called often (seen live with the viewfinder) - after which even the
    panel's uploads failed. Textures are created on SteamVR's adapter, shareable."""

    def __init__(self, dev: D3D11Device) -> None:
        self.dev = dev
        self.tex: list[int | None] = [None, None]
        self.size: tuple[int, int] | None = None
        self.i = 0

    def _create(self, w: int, h: int) -> int:
        d = D3D11_TEXTURE2D_DESC()
        d.Width, d.Height, d.MipLevels, d.ArraySize, d.Format = w, h, 1, 1, DXGI_R8G8B8A8_UNORM
        d.SampleDesc.Count, d.SampleDesc.Quality = 1, 0
        d.Usage, d.BindFlags, d.CPUAccessFlags, d.MiscFlags = (D3D11_USAGE_DEFAULT, D3D11_BIND_SHADER_RESOURCE, 0,
                                                               D3D11_RESOURCE_MISC_SHARED)
        t = c_void_p()
        _check(_vcall(self.dev.device, VT_DEVICE_CREATETEXTURE2D, HRESULT,
                      POINTER(D3D11_TEXTURE2D_DESC), c_void_p, POINTER(c_void_p))(byref(d), None, byref(t)),
               "CreateTexture2D(overlay)")
        return t.value

    def update(self, rgba: np.ndarray) -> int:
        """Upload RGBA8 pixels (H, W, 4); returns the ID3D11Texture2D* to hand to SteamVR."""
        self.dev.ensure()
        arr = np.ascontiguousarray(rgba, dtype=np.uint8)
        h, w = arr.shape[:2]
        if self.size != (w, h):
            self.close()
            self.tex = [self._create(w, h), self._create(w, h)]
            self.size = (w, h)
        self.i ^= 1
        tex = self.tex[self.i]
        # UpdateSubresource(pDstResource, DstSubresource, pDstBox, pSrcData, SrcRowPitch, SrcDepthPitch)
        _vcall(self.dev.context, VT_CTX_UPDATESUBRESOURCE, None,
               c_void_p, c_uint, c_void_p, c_void_p, c_uint, c_uint)(
            c_void_p(tex), 0, None, c_void_p(arr.ctypes.data), w * 4, 0)
        # the copy must be COMPLETE before SteamVR opens the texture (else: previous image shown)
        self.dev.wait_gpu()
        return tex

    def close(self) -> None:
        for t in self.tex:
            _release(t)
        self.tex = [None, None]
        self.size = None
