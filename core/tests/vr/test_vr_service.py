"""VRService: attach-only behaviour, capture hand-off, import hygiene."""
from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

from connor.vr.mock import FakeMirror, FakeOpenVR
from connor.vr.service import VRService

from helpers import FakeAgent, FakeCore, FakeStore, FakeVoice, cnrf

CORE = Path(__file__).resolve().parents[2]
PY = sys.executable


def run(coro):
    return asyncio.run(coro)


async def wait_until(pred, timeout=3.0):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if pred():
            return True
        await asyncio.sleep(0.02)
    return pred()


def make_service(tmp_path, probe, vr=None, **settings):
    core = FakeCore(tmp_path, **settings)
    vr = vr or FakeOpenVR()
    svc = VRService(core, ovr=vr, process_probe=probe,
                    mirror_factory=lambda rt: FakeMirror(np.full((100, 100, 4), 50, np.uint8)),
                    fallback_grab=None, capture_store=FakeStore(tmp_path), poll_interval=0.01,
                    autosubmit_s=0.15, d3d_factory=None, generated_dir=tmp_path)
    return core, svc, vr


# --------------------------------------------------------------------------- attach-only
def test_no_init_while_vrserver_absent(tmp_path):
    async def main():
        core, svc, vr = make_service(tmp_path, probe=lambda: False)
        core.hub.bind_loop(asyncio.get_running_loop())
        for _ in range(10):
            await svc.attach_tick()
        assert vr.init_calls == 0 and svc.runtime is None and not svc.connected
    run(main())


def test_disabled_never_attaches(tmp_path):
    async def main():
        core, svc, vr = make_service(tmp_path, probe=lambda: True, enabled=False)
        core.hub.bind_loop(asyncio.get_running_loop())
        for _ in range(5):
            await svc.attach_tick()
        assert vr.init_calls == 0
    run(main())


def test_attach_when_running_then_detach_on_quit_and_wait_for_exit(tmp_path):
    state = {"running": True}

    async def main():
        core, svc, vr = make_service(tmp_path, probe=lambda: state["running"])
        core.hub.bind_loop(asyncio.get_running_loop())
        await svc.attach_tick()
        assert vr.init_calls == 0                     # waits one extra poll for SteamVR to settle
        await svc.attach_tick()
        assert await wait_until(lambda: svc.connected)
        assert vr.init_calls == 1 and vr.app_type == vr.VRApplication_Overlay
        assert await wait_until(lambda: any(t == "vr.status" and d.get("connected") for t, d in core.events))
        assert await wait_until(lambda: core.hub.state["vr"].get("connected"))   # set_state is a 2nd coroutine

        vr.push_event("Quit")
        assert await wait_until(lambda: svc.runtime is not None and not svc.runtime.is_alive())
        assert vr.quit_acknowledged and vr.shutdown_calls == 1
        assert await wait_until(lambda: core.hub.state["vr"] == {"connected": False})
        for _ in range(5):                            # vrserver still shutting down -> don't re-attach
            await svc.attach_tick()
        assert vr.init_calls == 1
        state["running"] = False
        await svc.attach_tick()
        state["running"] = True
        await svc.attach_tick()
        await svc.attach_tick()
        assert await wait_until(lambda: svc.connected)
        assert vr.init_calls == 2
        await svc.stop()
        assert not svc.connected and vr.shutdown_calls == 2
    run(main())


def test_init_failure_backs_off(tmp_path):
    async def main():
        vr = FakeOpenVR()
        vr.init_error = RuntimeError("VRInitError_Init_HmdNotFound")
        core, svc, _ = make_service(tmp_path, probe=lambda: True, vr=vr)
        core.hub.bind_loop(asyncio.get_running_loop())
        await svc.attach_tick()
        await svc.attach_tick()
        assert await wait_until(lambda: svc.runtime is not None and not svc.runtime.is_alive())
        for _ in range(5):
            await svc.attach_tick()
        assert vr.init_calls == 1                     # retry only after INIT_RETRY_S
    run(main())


def test_settings_disable_detaches(tmp_path):
    async def main():
        core, svc, vr = make_service(tmp_path, probe=lambda: True)
        core.hub.bind_loop(asyncio.get_running_loop())
        await svc.attach_tick()
        await svc.attach_tick()
        assert await wait_until(lambda: svc.connected)
        core.settings.update({"vr": {"enabled": False}})
        await svc.attach_tick()
        assert svc.runtime is None and vr.shutdown_calls == 1
    run(main())


# --------------------------------------------------------------------------- frames + events
def test_frames_dropped_when_disconnected_and_toasts_forwarded(tmp_path):
    async def main():
        core, svc, vr = make_service(tmp_path, probe=lambda: True, panel_mode="follow")
        core.hub.bind_loop(asyncio.get_running_loop())
        await svc.start()
        await core.hub.dispatch_frame(cnrf(2, 2))
        assert not svc.frame_slot.pending             # not connected -> ignored
        assert await wait_until(lambda: svc.connected)
        await core.hub.dispatch_frame(cnrf(2, 2))
        await core.hub.dispatch_frame(b"junk")
        assert await wait_until(lambda: (vr.overlay_by_key("connor.panel") or {}).get("raw") is not None)
        await core.hub.notify("Timer", "done", haptic=True)
        assert await wait_until(lambda: vr.overlay_by_key("connor.toast")["visible"])
        await svc.stop()
    run(main())


# --------------------------------------------------------------------------- capture hand-off
def _capture(svc, talk_held=False):
    img = np.full((40, 60, 4), 200, np.uint8)
    return svc._handle_frame_capture(img, "vr_frame", {"uv_rect": [0, 0, 1, 1]}, talk_held)


def test_capture_is_not_auto_asked_by_default_and_stays_pending(tmp_path):
    async def main():
        core, svc, vr = make_service(tmp_path, probe=lambda: False)
        core.hub.bind_loop(asyncio.get_running_loop())
        agent = core.services["agent"] = FakeAgent()
        await _capture(svc)
        cap = next(d for t, d in core.events if t == "vr.capture")
        assert cap["capture_id"] == "cap1" and cap["width"] == 60 and cap["url"].startswith("http://")
        card = next(d for t, d in core.events if t == "card")
        assert card["kind"] == "capture" and card["data"]["capture_id"] == "cap1" and card["data"]["prompt"] == ""
        await asyncio.sleep(0.4)                      # well past autosubmit_s
        assert agent.submits == []                    # photo only - the user asks by voice
        assert not svc._tasks                         # no autosubmit task was even scheduled
        # the agent's legacy max_age_s=20 can't shorten the 120 s pending window
        svc.pending.clock = lambda: time.monotonic() + 100
        assert svc.take_pending_capture(max_age_s=20) == "cap1"
        assert svc.take_pending_capture() is None
    run(main())


def test_pending_capture_expires_after_two_minutes(tmp_path):
    """120 s, fixed (pending.CAPTURE_PENDING_S): not a setting. A caller's own age can only lengthen it."""
    from connor.vr.pending import CAPTURE_PENDING_S
    assert CAPTURE_PENDING_S == 120.0

    async def main():
        core, svc, vr = make_service(tmp_path, probe=lambda: False)
        core.hub.bind_loop(asyncio.get_running_loop())
        await _capture(svc)
        svc.pending.clock = lambda: time.monotonic() + CAPTURE_PENDING_S + 1
        assert svc.take_pending_capture(max_age_s=20) is None
        await _capture(svc)
        svc.pending.clock = lambda: time.monotonic() + CAPTURE_PENDING_S - 5
        assert svc.take_pending_capture(max_age_s=20) is not None
    run(main())


def test_capture_auto_ask_setting_restores_old_behaviour(tmp_path):
    async def main():
        core, svc, vr = make_service(tmp_path, probe=lambda: False, capture_auto_ask=True)
        core.hub.bind_loop(asyncio.get_running_loop())
        agent = core.services["agent"] = FakeAgent()
        await _capture(svc)
        assert not agent.submits
        await asyncio.sleep(0.3)
        assert agent.submits == [("What am I looking at?", ["cap1"], "vr")]
        assert svc.take_pending_capture() is None
    run(main())


def test_talk_after_shutter_hands_capture_to_voice(tmp_path):
    async def main():
        core, svc, vr = make_service(tmp_path, probe=lambda: False)
        core.hub.bind_loop(asyncio.get_running_loop())
        agent = core.services["agent"] = FakeAgent()
        voice = core.services["voice"] = FakeVoice()
        await _capture(svc)
        svc.on_talk(True)                             # within the claim window
        await asyncio.sleep(0.05)
        svc.on_talk(False)
        await asyncio.sleep(0.3)
        assert voice.calls == ["talk_pressed", "talk_released"]
        assert agent.submits == []
        assert svc.take_pending_capture() == "cap1"   # the agent attaches it to the utterance
        assert svc.take_pending_capture() is None
    run(main())


def test_talk_held_at_shutter_and_listening_state_block_autosubmit(tmp_path):
    async def main():
        core, svc, vr = make_service(tmp_path, probe=lambda: False, capture_auto_ask=True)
        core.hub.bind_loop(asyncio.get_running_loop())
        agent = core.services["agent"] = FakeAgent()
        await _capture(svc, talk_held=True)
        await asyncio.sleep(0.3)
        assert agent.submits == []
        core.hub.state["listening"] = True            # e.g. desktop hotkey PTT in progress
        await _capture(svc)
        await asyncio.sleep(0.3)
        assert agent.submits == [] and svc.take_pending_capture() == "cap2"
    run(main())


def test_public_api_when_disconnected(tmp_path):
    async def main():
        core, svc, vr = make_service(tmp_path, probe=lambda: False)
        core.hub.bind_loop(asyncio.get_running_loop())
        assert await svc.show_image("x.png") is False
        assert await svc.haptic() is False
        try:
            await svc._cmd_register_autolaunch({"enable": True}, None)
            raise AssertionError("should require a connection")
        except RuntimeError:
            pass
        assert vr.app_manifests == []
    run(main())


def test_show_image_and_haptic_when_connected(tmp_path):
    async def main():
        from PIL import Image
        core, svc, vr = make_service(tmp_path, probe=lambda: True)
        core.hub.bind_loop(asyncio.get_running_loop())
        await svc.start()
        assert await wait_until(lambda: svc.connected)
        p = tmp_path / "pic.png"
        Image.new("RGB", (50, 30), "blue").save(p)
        assert await svc.show_image(str(p), "a caption")
        assert vr.overlay_by_key("connor.image")["visible"]
        assert await svc.haptic("left", 30, 0.4)
        assert await wait_until(lambda: ("haptic_left", 0.03, 0.4) in [(h, round(d, 3), a) for h, d, a in vr.haptics])
        res = await svc._cmd_capture_now({}, None)
        assert res["capture_id"] and res["source"] == "vr_full"
        await svc.stop()
    run(main())


# --------------------------------------------------------------------------- import hygiene
def test_import_service_and_tools_does_not_load_openvr():
    code = ("import sys; import connor.vr.service, connor.vr.runtime; "
            "from connor.tools import load_all, failed, registry; load_all(); "
            "assert 'openvr' not in sys.modules, 'openvr imported'; "
            "bad = {k: v for k, v in failed.items() if '.vr' in k}; assert not bad, bad; "
            "assert {'vr_status','vr_show_image','vr_capture_view','vr_panel'} <= set(registry.tools); print('ok')")
    r = subprocess.run([PY, "-c", code], cwd=CORE, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and "ok" in r.stdout, r.stdout + r.stderr


def test_tools_enabled_only_when_connected(tmp_path):
    from connor.tools.vr import vr_tools  # noqa: F401
    from connor.tools.base import registry

    class Core:
        services = {}
    assert not registry.tools["vr_status"].enabled(Core)

    class V:
        connected = True
    Core.services = {"vr": V()}
    assert registry.tools["vr_panel"].enabled(Core)


def test_cards_pop_up_in_vr(tmp_path):
    async def main():
        from PIL import Image
        loaded = []

        async def loader(url):
            loaded.append(url)
            return Image.new("RGBA", (200, 200), "blue")

        core, svc, vr = make_service(tmp_path, probe=lambda: True, panel_mode="follow")
        svc._image_loader = loader
        core.hub.bind_loop(asyncio.get_running_loop())
        await svc.start()
        assert await wait_until(lambda: svc.connected)
        await core.hub.card("text", {"title": "Long", "body": "x" * 1000})        # too long: no pop-up
        await core.hub.card("qr", {"mode": "read", "text": "hello", "image_url": "http://example/c.jpg"})
        assert await wait_until(lambda: vr.overlay_by_key("connor.popup")["visible"])
        assert loaded == ["http://example/c.jpg"]
        assert vr.overlay_by_key("connor.popup")["uploads"] == 1
        await _capture(svc)                                                        # own hand-frame shot:
        await asyncio.sleep(0.2)                                                   # polaroid, not a pop-up
        assert vr.overlay_by_key("connor.popup")["uploads"] == 1
        core.settings.update({"vr": {"popup_cards": False}})
        await core.hub.card("price", {"symbol": "BTC", "price": 1})
        await asyncio.sleep(0.2)
        assert vr.overlay_by_key("connor.popup")["uploads"] == 1
        await svc.stop()
    run(main())


def test_a_cancelled_timer_changes_its_pop_up_and_starts_nothing_new(tmp_path):
    from connor.vr import popup

    async def main():
        core, svc, vr = make_service(tmp_path, probe=lambda: True, panel_mode="follow")
        core.hub.bind_loop(asyncio.get_running_loop())
        await svc.start()
        assert await wait_until(lambda: svc.connected)
        timer = {"timer_id": 7, "label": "Pasta", "due_ts": time.time() + 600, "kind": "timer"}
        await core.hub.card("timer", timer)
        pop = vr.overlay_by_key("connor.popup")
        assert await wait_until(lambda: pop["uploads"] == 1 and pop["visible"])
        shown = svc.runtime._popup

        # another timer's end touches nothing
        await core.hub.emit("timer.ended", {"timer_id": 8, "status": "cancelled", "ended_ts": time.time()})
        await asyncio.sleep(0.2)
        assert pop["uploads"] == 1

        seen = []
        real = popup.render_card
        popup.render_card = lambda kind, data, images=None: (seen.append(dict(data)), real(kind, data, images))[1]
        try:
            await core.hub.emit("timer.ended", {"timer_id": 7, "status": "cancelled", "ended_ts": time.time()})
            assert await wait_until(lambda: pop["uploads"] == 2)
        finally:
            popup.render_card = real
        assert seen and seen[-1]["status"] == "cancelled" and seen[-1]["timer_id"] == 7
        assert svc.runtime._popup == shown                                        # no new time, no new fade
        await svc.stop()
    run(main())


def test_a_timer_ending_with_no_pop_up_up_draws_nothing(tmp_path):
    async def main():
        core, svc, vr = make_service(tmp_path, probe=lambda: True, panel_mode="follow")
        core.hub.bind_loop(asyncio.get_running_loop())
        await svc.start()
        assert await wait_until(lambda: svc.connected)
        await core.hub.emit("timer.ended", {"timer_id": 7, "status": "done", "ended_ts": time.time()})
        await asyncio.sleep(0.2)
        pop = vr.overlay_by_key("connor.popup")
        assert pop is None or pop["uploads"] == 0
        await svc.stop()
    run(main())


def test_generated_manifest_is_absolute_and_never_autolaunches(tmp_path):
    import json
    core, svc, vr = make_service(tmp_path, probe=lambda: False)
    p = Path(svc.prepare_app_manifest())
    assert p.parent == tmp_path
    app = json.loads(p.read_text(encoding="utf-8"))["applications"][0]
    assert app["app_key"] == "connor.assistant"
    assert Path(app["action_manifest_path"]).is_absolute() and Path(app["action_manifest_path"]).exists()
    assert Path(app["image_path"]).exists()
    assert "autolaunch" not in json.dumps(app).lower()


# --------------------------------------------------------------------------- live subtitles
# The VR core only exposes the subtitle bar (subtitle_show / subtitle_hide); the live_translation
# module's SubtitleController drives it from interpreter.* events.
async def _connected_service(tmp_path, running=None, **lt_settings):
    from connor.modules.live_translation.service import SubtitleController
    core, svc, vr = make_service(tmp_path, probe=lambda: True)
    core.hub.bind_loop(asyncio.get_running_loop())
    await svc.start()
    assert await wait_until(lambda: svc.connected)
    core.services["vr"] = svc
    if lt_settings:
        core.settings.update({"modules": {"live_translation": lt_settings}})
    subs = SubtitleController(core, lambda: core.settings.s.modules.section("live_translation"),
                              is_running=running)
    core.hub.on_event(subs.on_event)
    return core, svc, vr, subs


def test_subtitles_throttled_and_hidden_on_stop(tmp_path):
    async def main():
        core, svc, vr, subs = await _connected_service(tmp_path)
        await core.hub.emit("interpreter.state", {"running": True, "session_id": "s1", "from_lang": "ja-JP",
                                                  "to_lang": "en", "source": "device"})
        for i in range(60):                           # a burst of partials (~0.6 s)
            await core.hub.emit("interpreter.subtitle", {"original": f"o{i}", "translated": f"t{i}",
                                                         "final": False, "session_id": "s1"})
            await asyncio.sleep(0.01)
        await core.hub.emit("interpreter.subtitle", {"original": "o", "translated": "done", "final": True,
                                                     "session_id": "s1"})
        await asyncio.sleep(0.4)
        assert 2 <= subs.renders <= 9                 # capped at ~8/s, coalesced
        ov = vr.overlay_by_key("connor.subtitles")
        assert await wait_until(lambda: ov["visible"])
        n = subs.renders
        await core.hub.emit("interpreter.subtitle", {"original": "o", "translated": "done", "final": True,
                                                     "session_id": "s1"})
        await asyncio.sleep(0.3)
        assert subs.renders == n                      # unchanged text: no re-render
        await core.hub.emit("interpreter.subtitle", {"original": "x", "translated": "old", "session_id": "s0"})
        await asyncio.sleep(0.3)
        assert subs.renders == n                      # stale session ignored
        await core.hub.emit("interpreter.state", {"running": False, "session_id": "s1"})
        assert await wait_until(lambda: not ov["visible"])
        await core.hub.emit("interpreter.subtitle", {"original": "late", "translated": "late", "session_id": "s1"})
        await asyncio.sleep(0.3)
        assert not ov["visible"]                      # late line after stop doesn't bring it back
        subs.close()
        await svc.stop()
    run(main())


def test_subtitles_without_state_events_use_running_fallback(tmp_path):
    async def main():
        flag = {"running": True}                      # an emitter without interpreter.state events
        core, svc, vr, subs = await _connected_service(tmp_path, running=lambda: flag["running"])
        await core.hub.emit("interpreter.subtitle", {"original": "hola", "translated": "hello", "final": True})
        ov = vr.overlay_by_key("connor.subtitles")
        assert await wait_until(lambda: ov["visible"])
        flag["running"] = False                       # the session ended
        assert await wait_until(lambda: not ov["visible"], timeout=3.0)
        subs.close()
        await svc.stop()
    run(main())


def test_subtitles_setting_off(tmp_path):
    async def main():
        core, svc, vr, subs = await _connected_service(tmp_path, vr_subtitles=False)
        await core.hub.emit("interpreter.subtitle", {"original": "hola", "translated": "hello", "final": True})
        await asyncio.sleep(0.3)
        assert subs.renders == 0 and not vr.overlay_by_key("connor.subtitles")["visible"]
        subs.close()
        await svc.stop()
    run(main())


def test_subtitle_api_is_a_noop_while_disconnected(tmp_path):
    from PIL import Image
    core, svc, vr = make_service(tmp_path, probe=lambda: False)
    assert svc.subtitle_show(Image.new("RGBA", (10, 10)), 0.6, 0.9) is False
    svc.subtitle_hide()                               # never raises
