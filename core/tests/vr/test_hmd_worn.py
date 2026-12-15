"""The headset-worn signal: SteamVR's activity level as the runtime reports it."""
from __future__ import annotations

import pytest

from connor.vr import runtime as R
from connor.vr.mock import FakeMirror, FakeOpenVR  # noqa: F401
from connor.vr.runtime import VRRuntime

from helpers import FakeSvc


@pytest.fixture
def rt(tmp_path):
    vr = FakeOpenVR()
    r = VRRuntime(FakeSvc(tmp_path), vr)
    r.system = vr.init(vr.VRApplication_Overlay)
    return r, vr


def test_worn_until_the_headset_says_otherwise(rt):
    r, vr = rt
    r._check_hmd_worn(10.0)
    assert r.hmd_worn is True


def test_idle_or_standby_only_counts_after_the_grace_time(rt):
    r, vr = rt
    for level in (vr.k_EDeviceActivityLevel_Idle, vr.k_EDeviceActivityLevel_Standby,
                  vr.k_EDeviceActivityLevel_Idle_Timeout):
        r.hmd_worn, r._hmd_idle_since, r._hmd_checked_at = True, None, 0.0
        vr.activity_level = level
        r._check_hmd_worn(100.0)
        r._check_hmd_worn(100.0 + R.HMD_OFF_AFTER_S - 1)
        assert r.hmd_worn is True
        r._check_hmd_worn(100.0 + R.HMD_OFF_AFTER_S + 1)
        assert r.hmd_worn is False


def test_a_short_pause_does_not_count_and_activity_restarts_the_time(rt):
    r, vr = rt
    vr.activity_level = vr.k_EDeviceActivityLevel_Idle
    r._check_hmd_worn(100.0)
    vr.activity_level = vr.k_EDeviceActivityLevel_UserInteraction
    r._check_hmd_worn(110.0)
    vr.activity_level = vr.k_EDeviceActivityLevel_Idle
    r._check_hmd_worn(120.0)
    r._check_hmd_worn(120.0 + R.HMD_OFF_AFTER_S - 1)
    assert r.hmd_worn is True


def test_putting_it_back_on_is_published_at_once(rt):
    r, vr = rt
    vr.activity_level = vr.k_EDeviceActivityLevel_Standby
    r._check_hmd_worn(100.0)
    r._check_hmd_worn(100.0 + R.HMD_OFF_AFTER_S + 1)
    assert r.hmd_worn is False
    r._status_at = 500.0
    vr.activity_level = vr.k_EDeviceActivityLevel_UserInteraction
    r._check_hmd_worn(500.0)
    assert r.hmd_worn is True and r._status_at == 0.0          # status goes out on this tick


def test_an_unknown_level_or_a_failed_read_counts_as_worn(rt):
    r, vr = rt
    vr.activity_level = 0xFFFFFFFF                             # EDeviceActivityLevel_Unknown as uint32
    r._check_hmd_worn(100.0)
    r._check_hmd_worn(100.0 + R.HMD_OFF_AFTER_S + 5)
    assert r.hmd_worn is True

    def boom(i):
        raise RuntimeError("no HMD")
    r.system.getTrackedDeviceActivityLevel = boom
    r._check_hmd_worn(500.0)
    assert r.hmd_worn is True


def test_the_read_is_rate_limited(rt):
    r, vr = rt
    calls = []
    real = r.system.getTrackedDeviceActivityLevel
    r.system.getTrackedDeviceActivityLevel = lambda i: (calls.append(i), real(i))[1]
    for t in (10.0, 10.2, 10.9, 11.1):
        r._check_hmd_worn(t)
    assert len(calls) == 2
