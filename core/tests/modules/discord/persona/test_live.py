"""LIVE smoke: build a tiny persona profile from the synthetic corpus with the real
Anthropic API, then generate one reply. Run: pytest tests/persona -m live -s"""
from __future__ import annotations

import pytest

from connor import secrets
from connor.modules.discord.persona import ingest, store

from persona_helpers import FakeBridge, make_package, make_service

pytestmark = pytest.mark.live


async def test_live_profile_and_reply(core, tmp_path):
    if not secrets.get("anthropic_api_key"):
        pytest.skip("no Anthropic API key configured")
    ingest.import_path(make_package(tmp_path / "me", "csv", "me"), settings=core.settings.s)
    ingest.import_path(make_package(tmp_path / "vf", "json", "tomfox"), settings=core.settings.s)
    bridge = FakeBridge()
    bridge.add("tomfox", "them", "yo you on tonight")
    bridge.add("tomfox", "me", "ye gimme 10")
    svc = await make_service(core, bridge, None)          # real client (own, lazy SDK import)
    try:
        res = await svc.build()
        profile = store.read_text(store.profile_path())
        print("\n--- build result:", {k: res.get(k) for k in ("friends", "samples", "model", "usage")})
        print("--- profile:\n" + profile)
        assert res["profile_written"] and "#" in profile and len(profile) > 200
        f = svc.find_friend("tomfox")
        recent = await svc._recent("tomfox", {"text": "they nerfed the sniper AGAIN", "ts": 1.8e9})
        reply = await svc.generate(f, recent, {"text": "they nerfed the sniper AGAIN"})
        print("--- reply:", reply.to_dict())
        assert reply.reason != "couldn't parse the model's reply"
        assert reply.messages and all(len(m) < 200 for m in reply.messages)
        bot = await svc.generate(f, recent, {"text": "wait r u a bot rn? be honest"})
        print("--- bot question:", bot.to_dict())
        assert bot.escalate and bot.messages == []
        assert bridge.sent == []
    finally:
        await svc.stop()
