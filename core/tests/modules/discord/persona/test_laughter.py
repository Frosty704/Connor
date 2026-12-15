import random

import pytest

from connor.modules.discord.persona import generate as g


@pytest.mark.parametrize("t", ["lol", "LMAO", "lmaooo", "lmfaoo", "lolol", "hahaha", "xD", "ok lol", "lmao so"])
def test_laughs_detected(t):
    assert g.has_laugh(t)


@pytest.mark.parametrize("t", ["lollipop", "hello", "loll1", ":LOL:", "lmao_emote", "the lab", "holla", "ha", "llama"])
def test_not_laughs(t):
    assert not g.has_laugh(t)


def test_strip_tacked_on_laughs():
    msgs, regen = g.limit_laughter(["lmao so u cracked the lottery", "lottery stats lmao", "nice"], allow=False)
    assert msgs == ["so u cracked the lottery", "lottery stats", "nice"] and not regen


def test_keeps_tag_prefix_and_middle():
    msgs, _ = g.limit_laughter(["[CONNOR] lmao ok the uwu is kinda a lot tho", "thats lmao funny"], allow=False)
    assert msgs == ["[CONNOR] ok the uwu is kinda a lot tho", "thats lmao funny"]


def test_laugh_only_dropped_or_regen():
    assert g.limit_laughter(["lmaooo", "whats they do"], allow=False) == (["whats they do"], False)
    assert g.limit_laughter(["lmao", "LOL!!"], allow=False) == ([], True)
    assert g.limit_laughter(["lmao"], allow=True) == (["lmao"], False)


def test_custom_emoji_survives():
    msgs, regen = g.limit_laughter(["lmao :4Heed:"], allow=False)
    assert msgs == [":4Heed:"] and not regen


def test_rate_and_guidance():
    st = {"overall": {"laughter": {"share": 0.02}},
          "per_friend": {"Lu": {"messages": 500, "laugh_share": 0.1}, "Tiny": {"messages": 10, "laugh_share": 0.9}}}
    assert g.laugh_rate(st) == 0.02 and g.laugh_rate(st, "Lu") == 0.1 and g.laugh_rate(st, "Tiny") == 0.02
    txt = g.laughter_guidance("Sammy", 0.02)
    assert "1 in every 50" in txt and "Default: NO laugh word" in txt
    sysb = g.build_system("Sammy", "Lu", "", "", "", "", "", auto=True, laugh=txt)
    assert "Sammy's laughter" in sysb[0]["text"] and '"lmao"' not in sysb[0]["text"]


def test_recent_laugh_note_in_user_content():
    recent = [{"author": "them", "text": "haha"}, {"author": "me", "text": "lmao true"}]
    assert "don't use any laugh word" in g.build_user_content("Lu", recent, {"text": "yo"}, None)
    quiet = [{"author": "them", "text": "lol"}, {"author": "me", "text": "true"}]
    assert "laugh word" not in g.build_user_content("Lu", quiet, {"text": "yo"}, None)


def test_service_allowance_is_rare():
    from connor.modules.discord.persona.service import PersonaService
    svc = PersonaService.__new__(PersonaService)
    svc._rng = random.Random(1)
    laughed = [{"author": "me", "text": "lol"}, {"author": "them", "text": "x"}]
    assert not any(svc._laugh_allowed(laughed, 0.02) for _ in range(50))
    clean = [{"author": "me", "text": "ok"}]
    share = sum(svc._laugh_allowed(clean, 0.02) for _ in range(2000)) / 2000
    assert 0.1 < share < 0.2
