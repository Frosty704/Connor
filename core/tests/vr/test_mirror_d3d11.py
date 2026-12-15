"""Exercises the real D3D11 readback path (vtable indices) on the local GPU.

No SteamVR involved: we create our own texture + shader resource view, then run
D3D11Mirror.read_srv() - the same code GetMirrorTextureD3D11's SRV goes through.
Skipped when no D3D11 hardware device can be created.
"""
from __future__ import annotations

import ctypes
import sys
from ctypes import POINTER, Structure, byref, c_uint, c_void_p

import numpy as np
import pytest

from connor.vr import mirror as m

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")

VT_DEVICE_CREATESHADERRESOURCEVIEW = 7      # ID3D11Device: 3 CreateBuffer .. 5 CreateTexture2D, 6 3D, 7 CreateSRV
D3D11_USAGE_DEFAULT = 0
D3D11_BIND_SHADER_RESOURCE = 0x8


class D3D11_SUBRESOURCE_DATA(Structure):
    _fields_ = [("pSysMem", c_void_p), ("SysMemPitch", c_uint), ("SysMemSlicePitch", c_uint)]


@pytest.fixture
def mirror_dev():
    mr = m.D3D11Mirror(system=None, compositor=None)
    try:
        mr._ensure_device()
    except Exception as e:  # pragma: no cover - machine without D3D11 hardware
        pytest.skip(f"no D3D11 device: {e}")
    yield mr
    mr.close()


def _make_srv(mr, pixels: np.ndarray, fmt: int) -> tuple[int, int]:
    h, w = pixels.shape[:2]
    bpp = pixels.dtype.itemsize * pixels.shape[2]
    pixels = np.ascontiguousarray(pixels)
    desc = m.D3D11_TEXTURE2D_DESC()
    desc.Width, desc.Height, desc.MipLevels, desc.ArraySize, desc.Format = w, h, 1, 1, fmt
    desc.SampleDesc.Count, desc.SampleDesc.Quality = 1, 0
    desc.Usage, desc.BindFlags, desc.CPUAccessFlags, desc.MiscFlags = D3D11_USAGE_DEFAULT, D3D11_BIND_SHADER_RESOURCE, 0, 0
    init = D3D11_SUBRESOURCE_DATA(pixels.ctypes.data, w * bpp, 0)
    tex = c_void_p()
    hr = m._vcall(mr.device, m.VT_DEVICE_CREATETEXTURE2D, m.HRESULT, POINTER(m.D3D11_TEXTURE2D_DESC),
                  POINTER(D3D11_SUBRESOURCE_DATA), POINTER(c_void_p))(byref(desc), byref(init), byref(tex))
    m._check(hr, "CreateTexture2D")
    srv = c_void_p()
    hr = m._vcall(mr.device, VT_DEVICE_CREATESHADERRESOURCEVIEW, m.HRESULT, c_void_p, c_void_p, POINTER(c_void_p))(
        c_void_p(tex.value), None, byref(srv))
    m._check(hr, "CreateShaderResourceView")
    return tex.value, srv.value


@pytest.mark.parametrize("fmt", [m.DXGI_B8G8R8A8_UNORM, m.DXGI_R8G8B8A8_UNORM_SRGB])
def test_read_srv_roundtrip_8bit(mirror_dev, fmt):
    h, w = 37, 61                                   # odd size -> RowPitch padding exercised
    px = np.zeros((h, w, 4), np.uint8)
    px[..., 0] = np.arange(w)[None, :]
    px[..., 1] = np.arange(h)[:, None]
    px[..., 2] = 200
    px[..., 3] = 255
    tex, srv = _make_srv(mirror_dev, px, fmt)
    try:
        out = mirror_dev.read_srv(srv)
    finally:
        m._release(srv)
        m._release(tex)
    assert out.shape == (h, w, 4)
    if fmt == m.DXGI_B8G8R8A8_UNORM:               # memory is B,G,R,A
        assert np.array_equal(out[..., 0], px[..., 2]) and np.array_equal(out[..., 2], px[..., 0])
    else:
        assert np.array_equal(out[..., :3], px[..., :3])
    assert np.all(out[..., 3] == 255)


def test_device_on_dxgi_adapter_index():
    class Sys:
        def getDXGIOutputInfo(self):
            return 0                                 # what SteamVR reports for the primary GPU
    mr = m.D3D11Mirror(system=Sys(), compositor=None)
    adapter = mr._adapter()
    assert adapter                                   # IDXGIFactory1::EnumAdapters(0) worked
    m._release(adapter)
    mr._ensure_device()
    assert mr.device and mr.context
    mr.close()


def test_read_srv_float16(mirror_dev):
    px = np.zeros((8, 8, 4), np.float16)
    px[..., 0] = 1.0
    px[..., 3] = 1.0
    tex, srv = _make_srv(mirror_dev, px, m.DXGI_R16G16B16A16_FLOAT)
    try:
        out = mirror_dev.read_srv(srv)
    finally:
        m._release(srv)
        m._release(tex)
    assert out.shape == (8, 8, 4) and np.all(out[..., 0] == 255) and np.all(out[..., 1] == 0)


def test_context_vtable_tail_indices(mirror_dev):
    # Flush (111) sits between ClearState (110) and GetType (112) / GetContextFlags (113);
    # if GetType/GetContextFlags answer correctly for an immediate context, Flush's slot is right too.
    ctx = mirror_dev.context
    assert m._vcall(ctx, m.VT_CTX_GETTYPE, ctypes.c_int)() == 0          # D3D11_DEVICE_CONTEXT_IMMEDIATE
    assert m._vcall(ctx, m.VT_CTX_GETCONTEXTFLAGS, ctypes.c_uint)() == 0
    mirror_dev.dev.flush()


def test_overlay_texture_upload_roundtrip(mirror_dev):
    """OverlayTexture (SetOverlayTexture path): UpdateSubresource into a shared RGBA8 texture."""
    tex = m.OverlayTexture(mirror_dev.dev)
    try:
        h, w = 21, 33
        px = np.zeros((h, w, 4), np.uint8)
        px[..., 0] = np.arange(w)[None, :]
        px[..., 1] = 99
        px[..., 3] = 255
        ptr1 = tex.update(px)
        ptr2 = tex.update(px)
        assert ptr1 and ptr2 and ptr1 != ptr2                  # double-buffered
        srv = c_void_p()
        hr = m._vcall(mirror_dev.device, VT_DEVICE_CREATESHADERRESOURCEVIEW, m.HRESULT, c_void_p, c_void_p,
                      POINTER(c_void_p))(c_void_p(ptr2), None, byref(srv))
        m._check(hr, "CreateShaderResourceView")
        try:
            out = mirror_dev.read_srv(srv.value)
        finally:
            m._release(srv.value)
        assert np.array_equal(out[..., :3], px[..., :3])
        tex.update(np.zeros((5, 6, 4), np.uint8))              # resize re-creates the textures
        assert tex.size == (6, 5)
    finally:
        tex.close()


def test_wait_gpu_event_query(mirror_dev):
    dev = mirror_dev.dev
    assert dev.wait_gpu(timeout_s=1.0) is True
    q = dev._query
    assert q and dev.wait_gpu(timeout_s=1.0) is True and dev._query == q      # query reused


def test_overlay_texture_contents_complete_on_return(mirror_dev):
    """Each update's pixels are already in the returned texture (no previous-image lag)."""
    tex = m.OverlayTexture(mirror_dev.dev)
    try:
        for val in (10, 200, 77):
            px = np.full((64, 64, 4), val, np.uint8)
            ptr = tex.update(px)
            srv = c_void_p()
            m._check(m._vcall(mirror_dev.device, VT_DEVICE_CREATESHADERRESOURCEVIEW, m.HRESULT, c_void_p,
                              c_void_p, POINTER(c_void_p))(c_void_p(ptr), None, byref(srv)), "SRV")
            try:
                assert int(mirror_dev.read_srv(srv.value)[0, 0, 0]) == val
            finally:
                m._release(srv.value)
    finally:
        tex.close()
