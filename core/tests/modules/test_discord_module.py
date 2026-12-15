"""Discord module spec: friends -> vocabulary, cards routed to the friend's conversation, tools
owned and eager, prompt only while running. (Bridge/persona behaviour: tests/modules/discord/.)"""
from __future__ import annotations

import types

from connor.agent import history
from connor.config import Settings
from connor.modules import discover, import_tools, register_cards
from connor.tools import registry
from connor.vr import popup


def test_spec():
    m = discover()["discord"]
    assert m.ui["tab"] == {"id": "persona", "label": "Discord"} and m.ui["chat_subtabs"]
    assert m.requires.platform == "win32"
    import_tools("discord")
    owned = {t.name for t in registry.of_module("discord")}
    assert {"discord_send_message", "discord_send_image", "discord_draft_reply", "discord_search_history"} <= owned
    assert {t.name for t in registry.of_module("discord") if t.eager} == {"discord_send_message", "discord_send_image"}
    assert "Discord" in m.prompt(None)


def test_friends_are_vocabulary():
    s = Settings.model_validate({"modules": {"discord": {"friends": [
        {"name": "alice", "aliases": ["Ali"]}, {"name": "Bob"}]}}})
    ctx = types.SimpleNamespace(settings=s.modules.section("discord"))
    assert discover()["discord"].vocab_words(ctx) == ["alice", "Ali", "Bob"]


def test_cards_route_to_friend_and_never_pop_up():
    unreg = register_cards("discord")
    try:
        assert history.card_conversation("discord_draft", {"friend": "Bob"}) == "discord:bob"
        assert history.card_conversation("discord_autoreply", {}) == "general"
        assert not popup.eligible("discord_draft", {"friend": "Bob"})
        from connor import cards
        assert cards.replayed("discord_draft") is False
    finally:
        for u in unreg:
            u()
