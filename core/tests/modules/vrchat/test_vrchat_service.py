"""VRChatService: event hooks, typing indicator, scrolling playback, pacing (fake clock)."""
from __future__ import annotations

import asyncio
from pathlib import Path

from connor.config import SettingsStore
from connor.hub import Hub
from connor.modules.vrchat.chatbox import vlen
from connor.modules.vrchat.osc import chatbox_input, chatbox_typing
from connor.modules.vrchat.service import VRChatService


class FakeCore:
    def __init__(self, tmp_path: Path, **vrchat) -> None:
        self.hub = Hub()
        self.settings = SettingsStore(path=tmp_path / "settings.json")
        self.settings.update({"modules": {"vrchat": {"chatbox_enabled": True, **vrchat}}})
        self.services: dict = {}


class RecordingSender:
    def __init__(self, clock) -> None:
        self.clock = clock
        self.packets: list[tuple[float, bytes, str, int]] = []
        self.last_error = ""
        self.closed = False

    def send(self, packet, host, port):
        self.packets.append((self.clock.t, packet, host, port))
        return True

    def close(self):
        self.closed = True

    def chats(self):
        return [(t, p) for t, p, *_ in self.packets if p.startswith(b"/chatbox/input")]

    def chat_texts(self):
        out = []
        for _, p in self.chats():
            body = p[16 + 8:]                     # "/chatbox/input" (16) + ",sXX" (8)
            out.append(body.split(b"\x00", 1)[0].decode())
        return out

    def typing(self):
        return [p == chatbox_typing(True) for _, p, *_ in self.packets if p.startswith(b"/chatbox/typing")]


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    async def sleep(self, s: float) -> None:
        self.t += max(0.0, s)
        await asyncio.sleep(0)


def make(tmp_path, **vrchat):
    core = FakeCore(tmp_path, **vrchat)
    clock = FakeClock()
    sender = RecordingSender(clock)
    svc = VRChatService(core, sender=sender, clock=clock, sleep=clock.sleep)
    return core, svc, sender, clock


async def settle(svc, limit=5000):
    for _ in range(limit):
        if not (svc._job and not svc._job.done()):
            return
        await asyncio.sleep(0)
    raise AssertionError("job did not finish")


def run(coro):
    return asyncio.run(coro)


LONG = " ".join(f"word{i}" for i in range(150))


def test_reply_flow_typing_and_send(tmp_path):
    async def main():
        core, svc, sender, clock = make(tmp_path)
        hub = core.hub
        hub.bind_loop(asyncio.get_running_loop())
        await svc.start()
        await hub.emit("chat.user", {"turn_id": "t1", "text": "what time is it?"})
        await hub.set_state(thinking=True)
        await hub.emit("chat.delta", {"turn_id": "t1", "text": "It's"})
        assert sender.typing() == [True]                       # deduplicated
        await hub.set_state(thinking=False)
        await hub.emit("chat.done", {"turn_id": "t1", "text": "It's **3 PM**.\n\n- enjoy"})
        await settle(svc)
        assert sender.typing() == [True, False]
        assert sender.chats()[0][1] == chatbox_input("It's 3 PM. • enjoy", True, False)
        st = svc.status
        assert st["enabled"] and st["last_sent"]["text"] == "It's 3 PM. • enjoy" and st["queue"] == 0
        await svc.stop()
        assert sender.closed
    run(main())


def test_disabled_sends_nothing(tmp_path):
    async def main():
        core, svc, sender, clock = make(tmp_path, chatbox_enabled=False)
        core.hub.bind_loop(asyncio.get_running_loop())
        await svc.start()
        await core.hub.emit("chat.user", {"turn_id": "t1", "text": "hi"})
        await core.hub.emit("chat.done", {"turn_id": "t1", "text": "hello"})
        await asyncio.sleep(0)
        assert sender.packets == []
    run(main())


def test_errors_and_interrupted_not_sent(tmp_path):
    async def main():
        core, svc, sender, clock = make(tmp_path)
        core.hub.bind_loop(asyncio.get_running_loop())
        await svc.start()
        await core.hub.emit("chat.user", {"turn_id": "t1", "text": "hi"})
        await core.hub.emit("chat.error", {"turn_id": "t1", "error": "API key rejected"})
        await core.hub.emit("chat.user", {"turn_id": "t2", "text": "hi"})
        await core.hub.emit("chat.done", {"turn_id": "t2", "text": "partial", "interrupted": True})
        await asyncio.sleep(0)
        assert sender.chats() == []
        assert sender.typing() == [True, False, True, False]
    run(main())


def test_include_user_prefix_and_options(tmp_path):
    async def main():
        core, svc, sender, clock = make(tmp_path, include_user=True, prefix="🤖 ", show_typing=False)
        core.hub.bind_loop(asyncio.get_running_loop())
        await svc.start()
        await core.hub.emit("chat.user", {"turn_id": "t1", "text": "how *are* you?"})
        await settle(svc)
        await core.hub.emit("chat.done", {"turn_id": "t1", "text": "Fine."})
        await settle(svc)
        texts = sender.chat_texts()
        assert texts == ["Q: how are you?", "🤖 Fine."]
        assert sender.chats()[1][1] == chatbox_input("🤖 Fine.", True, False)     # the notification sound is never asked for
        assert sender.typing() == []
        times = [t for t, _ in sender.chats()]
        assert times[1] - times[0] >= 1.6 - 1e-9
    run(main())


def test_long_reply_scrolls_with_hold_and_pacing(tmp_path):
    async def main():
        core, svc, sender, clock = make(tmp_path, scroll_hold_s=3.0, clear_after_s=10.0)
        core.hub.bind_loop(asyncio.get_running_loop())
        await svc.start()
        await core.hub.emit("chat.done", {"turn_id": "t1", "text": LONG})
        await settle(svc)
        texts = sender.chat_texts()
        assert len(texts) > 3 and texts[-1] == ""                # cleared at the end
        assert all(vlen(t) <= 144 for t in texts)
        assert texts[0].startswith("word0 ") and texts[-2].endswith("word149")
        seen = set(w for t in texts for w in t.split())
        assert seen == set(LONG.split())
        times = [t for t, _ in sender.chats()]
        for a, b in zip(times[:-2], times[1:-1]):
            assert b - a >= 3.0 - 1e-9                           # scroll hold
        assert times[-1] - times[-2] >= 10.0 - 1e-9
    run(main())


def test_new_reply_cancels_old_scroll(tmp_path):
    async def main():
        core, svc, sender, clock = make(tmp_path)
        core.hub.bind_loop(asyncio.get_running_loop())
        await svc.start()
        await core.hub.emit("chat.done", {"turn_id": "t1", "text": LONG})
        while len(sender.chats()) < 2:
            await asyncio.sleep(0)
        n_before = len(sender.chats())
        assert n_before == 2 and svc.status["queue"] > 0 and svc.status["scrolling"]
        await core.hub.emit("chat.user", {"turn_id": "t2", "text": "stop"})
        await core.hub.emit("chat.done", {"turn_id": "t2", "text": "New answer."})
        await settle(svc)
        texts = sender.chat_texts()
        assert texts[-1] == "New answer."
        assert len(texts) == n_before + 1                        # old scroll did not continue
    run(main())


def test_pacing_never_exceeds_vrchat_limits(tmp_path):
    async def main():
        core, svc, sender, clock = make(tmp_path, scroll_hold_s=1.0)
        core.hub.bind_loop(asyncio.get_running_loop())
        await svc.start()
        # a burst of replies + tests; each cancels the previous, all share one pacer
        for i in range(12):
            await core.hub.emit("chat.done", {"turn_id": f"t{i}", "text": f"reply {i} " + LONG})
            for _ in range(3):
                await asyncio.sleep(0)
            await svc._cmd_test({"text": f"test {i}"})
            await asyncio.sleep(0)
        await core.hub.emit("chat.done", {"turn_id": "last", "text": LONG})
        await settle(svc)
        times = [t for t, _ in sender.chats()]
        assert len(times) > 10
        for a, b in zip(times, times[1:]):
            assert b - a >= 1.0 - 1e-9
        for i in range(len(times) - 5):
            assert times[i + 5] - times[i] >= 5.0 - 1e-9, "more than 5 messages within 5 s"
    run(main())


def test_test_command_works_when_disabled_and_status(tmp_path):
    async def main():
        core, svc, sender, clock = make(tmp_path, chatbox_enabled=False, port=9123)
        core.hub.bind_loop(asyncio.get_running_loop())
        await svc.start()
        assert "vrchat.test" in core.hub.handlers and "vrchat.status" in core.hub.handlers
        r = await core.hub.handlers["vrchat.test"]({}, None)
        assert r["ok"] and r["messages"] == 1 and r["port"] == 9123
        await settle(svc)
        assert sender.packets[0][2:] == ("127.0.0.1", 9123)
        st = core.hub.handlers["vrchat.status"]({}, None)
        assert st["enabled"] is False and st["last_sent"]["text"] == r["first"]
    run(main())


def test_disabling_cancels_scroll_and_typing(tmp_path):
    async def main():
        core, svc, sender, clock = make(tmp_path)
        core.hub.bind_loop(asyncio.get_running_loop())
        await svc.start()
        await core.hub.emit("chat.user", {"turn_id": "t1", "text": "q"})
        assert sender.typing() == [True]
        core.settings.update({"modules": {"vrchat": {"chatbox_enabled": False}}})
        assert sender.typing() == [True, False]
        await core.hub.emit("chat.done", {"turn_id": "t1", "text": LONG})
        await asyncio.sleep(0)
        assert sender.chats() == []
    run(main())


def test_settings_defaults():
    from connor.config import Settings
    s = Settings()
    v = s.modules.section("vrchat")
    assert (v.chatbox_enabled, v.host, v.port, v.show_typing, v.include_user, v.prefix,
            v.scroll_hold_s, v.clear_after_s) == (True, "127.0.0.1", 9000, True, False, "", 3.0, 0.0)
    from connor.modules.vrchat.chatbox import MAX_CHARS, MIN_INTERVAL_S      # VRChat's own limits, not settings
    assert (MAX_CHARS, MIN_INTERVAL_S) == (144, 1.6)
    assert not {"notify_sound", "min_interval_s", "max_chars", "translation_tag", "speech_idle_off_s", "speech_pause_ms",
                "speech_sounds", "translate_from"} & set(type(v).model_fields)
    assert not s.modules.enabled.get("vrchat", False)        # the module itself is opt-in


def test_registered_as_module():
    from connor.core import SERVICE_MODULES
    from connor.modules import discover
    assert not any("vrchat" in m for m in SERVICE_MODULES)
    m = discover()["vrchat"]
    assert m.default_enabled is False and m.settings_model.__name__ == "VRChatSettings"
