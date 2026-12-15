import random

import pytest

from connor.modules.discord.bridge import client as C
from connor.modules.discord.bridge import winapi
from bridge_fakes import T0, FakeBackend, FakeDiscord, Msg, snowflake


def make(focus_on_open=False):
    f = FakeDiscord()
    f.focus_on_open = focus_on_open
    f.add_dm("tomfox", "tomfox", [
        Msg("tomfox", "hey", T0),
        Msg("tomfox", "you there?", T0 + 1),
        Msg("Sammy", "yeah", T0 + 2, emoji=":dino_nugget:"),
        Msg("tomfox", "cool", T0 + 3, edited=True),
        Msg("tomfox", "", T0 + 4, attachment=True),
    ])
    f.add_dm("LuLu", "luluuser1")
    f.add_dm("gee billy industries", "x", group=True)
    ui = C.DiscordUI(FakeBackend(f), typing_cps=1000, rng=random.Random(1))
    return f, ui


# ------------------------------------------------------------------ parsing
def test_snowflake_roundtrip():
    assert C.snowflake_ts(snowflake(T0)) == pytest.approx(T0, abs=0.001)
    # real id seen in the live spike; the UI showed "Sunday, November 1, 2026 2:59 PM"
    assert C.snowflake_ts("1566542236383059969") == pytest.approx(1793563174.101, abs=0.001)
    assert C.snowflake_ts(None) is None and C.snowflake_ts("x") is None


def test_account_from_sibling_texts():
    f, ui = make()
    acc = C.account(f.build())
    assert (acc.display, acc.username) == ("Sammy", "sammy704")


def test_logged_out_has_no_account():
    f, ui = make()
    f.logged_in = False
    assert not C.logged_in(f.build())


def test_dm_entries_and_unread_strip():
    f, ui = make()
    f.dm("LuLu").unread = 2
    root = f.build()
    es = {e.display: e for e in C.dm_entries(root)}
    assert es["tomfox"].username == "tomfox" and not es["tomfox"].unread
    assert es["LuLu"].username == "luluuser1" and es["LuLu"].unread
    assert es["gee billy industries"].group
    assert C.unread_strip(root) == [("LuLu", 2)]


def test_match_friend_exact_username_fuzzy_and_no_groups():
    f, ui = make()
    es = C.dm_entries(f.build())
    assert C.match_friend(es, "tomfox").display == "tomfox"
    assert C.match_friend(es, "@Luluuser1").display == "LuLu"
    assert C.match_friend(es, "lulu").display == "LuLu"
    assert C.match_friend(es, "tomfoxx").display == "tomfox"     # fuzzy >= 0.9
    assert C.match_friend(es, "tomfoz") is None                    # 0.875: too far, refuse
    assert C.match_friend(es, "gee billy industries") is None         # group DMs never match
    assert C.match_friend(es, "nobody") is None


def test_parse_messages_grouping_me_emoji_edited_attachment():
    f, ui = make()
    f.open("tomfox")
    msgs = C.parse_messages(f.build(), C.Account("Sammy", "sammy704"))
    assert [m["author"] for m in msgs] == ["them", "them", "me", "them", "them"]
    assert [m["name"] for m in msgs] == ["tomfox", "tomfox", "Sammy", "tomfox", "tomfox"]
    assert msgs[1]["text"] == "you there?"          # continuation keeps the group's author
    assert msgs[2]["text"] == "yeah:dino_nugget:"
    assert msgs[3]["text"] == "cool"                 # "(edited)" marker dropped
    assert msgs[4]["text"] == "[attachment]"
    assert msgs[0]["ts"] == pytest.approx(T0, abs=0.01)
    assert msgs[0]["id"] == f.dm("tomfox").msgs[0].id


def test_parse_first_item_continuation_uses_label():
    f, ui = make()
    f.open("tomfox")
    root = f.build()
    lst = C.message_list(root)
    lst.children = [c for c in lst.children if c.role != "listitem" or "message-username" not in
                    "".join(n.aid for n in c.walk())]
    msgs = C.parse_messages(root, None)
    assert msgs[0]["name"] == "tomfox"


def test_title_and_text_helpers():
    assert C.title_channel("@tomfox - Discord") == "tomfox"
    assert C.title_channel("Friends - Discord") is None
    assert C.prepare_text(" a\nb \r\n c ") == "a b c"
    assert C.texts_match("hi :)", "hi :)")
    assert C.texts_match("nice \U0001F604", "nice :smile:")
    assert not C.texts_match("hello there", "completely different")


# ------------------------------------------------------------------ navigation / reading
def test_read_opens_dm_and_limits():
    f, ui = make()
    msgs = ui.read("tomfox", limit=2)
    assert f.channel == "tomfox"
    assert [m["text"] for m in msgs] == ["cool", "[attachment]"]


def test_open_via_quick_switcher_when_not_in_list():
    f, ui = make()
    f.list_hidden.add("LuLu")
    assert ui.open_dm("luluuser1") == "LuLu"
    assert ("char", "@") in f.keys
    assert f.sent_enter() == 0                       # switcher result is invoked, never Enter


def test_switcher_uses_at_prefix_and_never_picks_a_server():
    # lead's bug: "Space Cat" also matched a server named "Space Cat Club"
    f, ui = make()
    f.add_dm("Space Cat", "spacecat")
    f.list_hidden.add("Space Cat")
    f.servers = ["Space Cat Club", "Space Cat"]
    f.switcher_ignores_at = True                   # even if servers leak into the results
    assert ui.open_dm("Space Cat") == "Space Cat"
    assert f.server_open is None and f.channel == "Space Cat"
    typed = "".join(k[1] for k in f.keys if k[0] == "char")
    assert typed == "@Space Cat"


def test_switcher_only_server_match_fails():
    f, ui = make()
    f.servers = ["Space Cat Club"]
    f.switcher_ignores_at = True
    assert ui.open_dm("Space Cat") is None
    assert f.server_open is None and f.channel is None
    assert ui.send("Space Cat", "hi") is False and f.sent_enter() == 0


def test_switcher_result_opening_other_dm_is_rejected():
    f, ui = make()
    f.add_dm("Space Cat", "spacecat")
    f.list_hidden.add("Space Cat")
    f.redirect_open = "LuLu"
    assert ui.open_dm("Space Cat") is None
    assert ui.send("Space Cat", "hi") is False and f.sent_enter() == 0


def test_channels_refused():
    f, ui = make()
    assert ui.open_dm("#general") is None
    assert "only handles DMs" in ui.last_error


def test_open_unknown_friend_fails_cleanly():
    f, ui = make()
    assert ui.open_dm("nobody") is None
    assert f.switcher is None                        # closed again with Escape
    assert "nobody" in ui.last_error


def test_go_home():
    f, ui = make()
    ui.open_dm("tomfox")
    assert ui.go_home() and f.channel is None


# ------------------------------------------------------------------ send
def test_send_happy_path_activates_clicks_types_enters_verifies():
    f, ui = make()
    assert ui.send("tomfox", "on my way\nbrb") is True
    d = f.dm("tomfox")
    assert d.msgs[-1].author == "Sammy" and d.msgs[-1].text == "on my way brb"
    assert f.compose == ""
    assert f.sent_enter() == 1
    first_char = next(i for i, k in enumerate(f.keys) if k[0] == "char")
    assert ("activate",) in f.keys[:first_char] and any(k[0] == "click" for k in f.keys[:first_char])


def test_send_already_focused_skips_activation():
    f, ui = make(focus_on_open=True)
    f.active = True
    assert ui.send("tomfox", "ok") is True
    assert ("activate",) not in f.keys


def test_send_unverified_returns_false_and_clears_draft():
    f, ui = make()
    f.enter_works = False
    assert ui.send("tomfox", "hello") is False
    assert f.compose == ""
    assert "draft cleared" in ui.last_error


@pytest.mark.parametrize("text,err", [("", "empty"), ("x" * 2001, "longer"), ("/shrug", "slash")])
def test_send_refuses_bad_text_without_typing(text, err):
    f, ui = make()
    assert ui.send("tomfox", text) is False
    assert err in ui.last_error
    assert not f.keys


def test_send_aborts_when_compose_belongs_to_other_dm():
    f, ui = make()
    ui.open_dm("tomfox")
    orig = f._build

    def wrong():
        root = orig()
        for n in root.walk():
            if n.role == "edit" and n.name.startswith("Message @"):
                n.name = "Message @someoneelse"
        return root
    f._build = wrong
    assert ui.send("tomfox", "hi") is False
    assert f.sent_enter() == 0


def test_send_escapes_autocomplete_before_enter():
    f, ui = make()
    assert ui.send("tomfox", "hi :smile") is True
    i_esc = f.keys.index(("key", winapi.VK_ESCAPE))
    i_ret = f.keys.index(("key", winapi.VK_RETURN))
    assert i_esc < i_ret


def test_send_unknown_friend():
    f, ui = make()
    assert ui.send("nobody", "hi") is False
    assert f.sent_enter() == 0


def test_type_and_clear_never_enters():
    f, ui = make()
    d = ui.open_dm("tomfox")
    assert ui.type_text(d, "connor test")
    assert f.compose == "connor test"
    assert ui.clear_compose(d) and f.compose == ""
    assert f.sent_enter() == 0


def test_a_draft_goes_in_one_step_with_select_all():
    f, ui = make()
    d = ui.open_dm("tomfox")
    f.compose = "left over from earlier"
    assert ui.clear_compose(d) and f.compose == ""
    assert ("key", winapi.VK_DELETE) in f.keys and ("key", winapi.VK_BACK) not in f.keys
    assert f.sent_enter() == 0


def test_a_draft_still_being_deleted_is_waited_for():
    """Discord is behind on the keys: a draft used to be reported stuck while it was clearing."""
    f, ui = make()
    d = ui.open_dm("tomfox")
    f.compose = "x" * 20
    f.select_all_works = False
    f.key_lag = 1.0
    assert ui.clear_compose(d) and f.compose == ""
    assert f.sent_enter() == 0


def test_a_draft_that_really_stays_is_reported_and_nothing_goes_out():
    f, ui = make()
    d = ui.open_dm("tomfox")
    f.compose = "stuck"
    f.post_key = lambda vk: None
    assert ui.clear_compose(d) is False
    assert f.compose == "stuck" and f.sent_enter() == 0


def test_no_focus_is_not_reported_as_a_stuck_draft():
    f, ui = make()
    d = ui.open_dm("tomfox")
    f.compose = "text"
    ui.focus_compose = lambda display: None
    assert ui.clear_compose(d) is False
    assert "focus" in ui.last_error


def test_not_ready_when_window_missing():
    f, ui = make()
    f.window_ok = False
    with pytest.raises(C.NotReady):
        ui.root()
