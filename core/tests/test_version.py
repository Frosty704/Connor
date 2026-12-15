"""One version number: the core's, the app's, and what the General tab shows."""
from __future__ import annotations

import json

from connor import __version__, paths


def test_core_and_app_agree():
    app = paths.ROOT / "app"
    assert json.loads((app / "package.json").read_text(encoding="utf-8"))["version"] == __version__
    assert json.loads((app / "package-lock.json").read_text(encoding="utf-8"))["version"] == __version__


def test_no_typed_version_in_what_connor_tells_other_services():
    for f in ("core.py", "mcp_client.py", "tools/info/_common.py"):
        assert "Connor/0." not in (paths.ROOT / "core" / "connor" / f).read_text(encoding="utf-8"), f


def test_a_character_on_connor_says_its_own_name_and_discord_keeps_the_owners():
    from connor.config import Persona
    from connor.modules.discord.settings import DiscordSettings
    assert Persona().connor.name_mode == "adopt" and Persona().connor.profile == "connor"
    assert DiscordSettings().surface.name_mode == "keep"


def test_the_badge_shows_the_real_version_not_a_typed_one():
    text = (paths.ROOT / "app" / "renderer" / "tabs" / "general.js").read_text(encoding="utf-8")
    assert "store.watch('version'" in text and "'v0." not in text
