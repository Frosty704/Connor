"""Real Discord replies and the per-DM prefix at the bridge, on the fake client. The behaviour the
fake copies (right click -> menu -> bar, Escape cancels a reply, a bar outlives its message) was
seen on real Discord Stable 1.0.9267; see the selector notes in client.py."""
import random

import pytest

from connor.modules.discord.bridge import client as C
from connor.modules.discord.bridge import winapi
from connor.modules.discord.common import apply_prefix, friend_prefix, strip_prefix
from connor.modules.discord.settings import DiscordFriend, clean_prefix
from bridge_fakes import T0, FakeBackend, FakeDiscord, Msg


def make():
    f = FakeDiscord()
    f.add_dm("tomfox", "tomfox", [
        Msg("tomfox", "first topic", T0),
        Msg("tomfox", "second topic", T0 + 1),
        Msg("Sammy", "yeah", T0 + 2),
        Msg("tomfox", "third topic", T0 + 3),
    ])
    f.add_dm("LuLu", "luluuser1", [Msg("LuLu", "other chat", T0 + 500)])
    return f, C.DiscordUI(FakeBackend(f), typing_cps=1000, rng=random.Random(1))


def target(f, n=0):
    return f.dm("tomfox").msgs[n].id


def last(f):
    return f.dm("tomfox").msgs[-1]


# ------------------------------------------------------------------ replying
def test_reply_goes_out_as_a_reply_to_that_message():
    f, ui = make()
    t = target(f)
    assert ui.send("tomfox", "about that", reply_to=t)
    assert last(f).text == "about that" and last(f).reply_to == t
    assert ui.last_reply == {"wanted": t, "opened": True, "verified": True, "why": ""}
    assert ui.last_send_status == "confirmed" and not f.replies


def test_parsed_message_says_what_it_replies_to():
    f, ui = make()
    t = target(f)
    ui.send("tomfox", "about that", reply_to=t)
    msgs = C.parse_messages(f.build(), C.Account("Sammy", "sammy704"))
    assert msgs[-1]["reply_to"] == t and msgs[-1]["text"] == "about that"
    assert "reply_to" not in msgs[0]


def test_escape_for_autocomplete_comes_before_the_reply():
    """Live: Escape cancels a pending reply even with text in the box, and send() needs Escape
    for any text with ':', '@' or '#'. Opening the reply first would lose it silently."""
    f, ui = make()
    t = target(f)
    f.autocomplete_on = True
    assert ui.send("tomfox", "well :smile", reply_to=t)
    assert last(f).reply_to == t and ui.last_reply["verified"]
    keys = [k for k in f.keys if k[0] in ("key", "right_click")]
    assert keys.index(("key", winapi.VK_ESCAPE)) < next(i for i, k in enumerate(keys) if k[0] == "right_click")


def test_text_stays_typed_before_the_message_is_touched():
    f, ui = make()
    ui.send("tomfox", "hi", reply_to=target(f))
    kinds = [k[0] for k in f.keys]
    assert kinds.index("char") < kinds.index("right_click")


def test_message_scrolled_out_of_view_is_brought_in_before_the_click():
    f, ui = make()
    t = target(f)
    f.scrolled_off.add(t)
    assert ui.send("tomfox", "older one", reply_to=t)
    assert f.scrolled_into == [t] and last(f).reply_to == t


def test_first_scroll_that_lands_short_is_repeated():
    """Live: the first ScrollIntoView landed below the viewport, the second in it."""
    f, ui = make()
    t = target(f)
    f.scrolled_off.add(t)
    real, tries = f._scroll_into_view, []

    def short_once(mid):
        tries.append(mid)
        if len(tries) > 1:
            real(mid)
    f._scroll_into_view = short_once
    assert ui.send("tomfox", "older one", reply_to=t)
    assert len(tries) == 2 and last(f).reply_to == t


def test_chat_scroller_is_the_scrolling_element_not_the_list():
    list_node = C.Node("list", cls="scrollerInner__36d07")
    outer = C.Node("group", cls="scroller__36d07 auto_eed6a8", children=[C.Node("group", children=[list_node])])
    root = C.Node("window", children=[outer]).link_parents()
    assert C.chat_scroller(root) is outer


def test_message_that_stays_out_of_view_is_never_clicked_blind():
    f, ui = make()
    t = target(f)
    f.scrolled_off.add(t)
    f._scroll_into_view = lambda mid: None
    assert ui.send("tomfox", "older one", reply_to=t)
    assert not any(k[0] == "right_click" for k in f.keys)
    assert last(f).reply_to == "" and "view" in ui.last_reply["why"]


# ------------------------------------------------------------------ falling back
@pytest.mark.parametrize("flag, why", [("menu_opens", "no Reply"), ("menu_has_reply", "no Reply"),
                                       ("reply_item_works", "didn't open")])
def test_reply_that_cant_be_set_up_goes_as_a_normal_message(flag, why):
    f, ui = make()
    setattr(f, flag, False)
    assert ui.send("tomfox", "still sent", reply_to=target(f))
    assert last(f).text == "still sent" and last(f).reply_to == ""
    assert why in ui.last_reply["why"] and not ui.last_reply["opened"]
    assert f.menu_for is None and not f.replies


def test_invented_target_goes_as_a_normal_message():
    f, ui = make()
    assert ui.send("tomfox", "plain", reply_to="123456789012345678")
    assert last(f).reply_to == "" and "isn't in this chat" in ui.last_reply["why"]
    assert not any(k[0] == "right_click" for k in f.keys)


def test_target_from_another_dm_is_refused():
    f, ui = make()
    other = f.dm("LuLu").msgs[0].id
    assert ui.send("tomfox", "plain", reply_to=other)
    assert last(f).reply_to == "" and "isn't in this chat" in ui.last_reply["why"]
    assert f.dm("LuLu").msgs[-1].text == "other chat"


def test_menu_on_the_wrong_message_is_closed_not_used():
    f, ui = make()
    f.menu_off_by_one = True
    assert ui.send("tomfox", "plain", reply_to=target(f, 1))
    assert last(f).reply_to == "" and "different message" in ui.last_reply["why"]
    assert f.menu_for is None


def test_without_dev_mode_the_bar_still_has_to_name_the_author():
    f, ui = make()
    f.dev_mode = False
    f.menu_off_by_one = True
    assert ui.send("tomfox", "plain", reply_to=target(f, 3))          # lands on the user's own message
    assert last(f).reply_to == "" and "names someone else" in ui.last_reply["why"]
    assert not f.replies


def test_stuck_bar_after_a_failed_setup_stops_the_send():
    """The text is in the box and the bar won't go: Enter would send a stray reply."""
    f, ui = make()
    f.dev_mode = False
    f.menu_off_by_one = True
    f.bar_stuck = True
    n = len(f.dm("tomfox").msgs)
    assert not ui.send("tomfox", "nope", reply_to=target(f, 3))
    assert len(f.dm("tomfox").msgs) == n and f.compose == ""
    assert "stuck" in ui.last_error


# ------------------------------------------------------------------ a bar left behind
def test_leftover_bar_doesnt_catch_a_plain_message():
    f, ui = make()
    f.open("tomfox")
    f.replies["tomfox"] = target(f)
    assert ui.send("tomfox", "unrelated")
    assert last(f).text == "unrelated" and last(f).reply_to == "" and not f.replies


def test_leftover_bar_is_cleared_before_a_reply_too():
    f, ui = make()
    f.open("tomfox")
    f.replies["tomfox"] = target(f, 1)
    t = target(f)
    assert ui.send("tomfox", "right one", reply_to=t)
    assert last(f).reply_to == t


def test_bar_that_wont_clear_sends_nothing():
    f, ui = make()
    f.open("tomfox")
    f.replies["tomfox"] = target(f)
    f.bar_stuck = True
    n = len(f.dm("tomfox").msgs)
    assert not ui.send("tomfox", "unrelated")
    assert len(f.dm("tomfox").msgs) == n and "stuck" in ui.last_error
    assert not any(k[0] == "char" for k in f.keys)


def test_failed_enter_leaves_no_bar_behind():
    f, ui = make()
    f.enter_works = False
    assert not ui.send("tomfox", "nope", reply_to=target(f))
    assert ui.last_send_status == "failed" and not f.replies and f.compose == ""
    f.enter_works = True
    assert ui.send("tomfox", "next one")
    assert last(f).text == "next one" and last(f).reply_to == ""


def test_bar_doesnt_catch_an_image(tmp_path):
    from PIL import Image
    p = tmp_path / "a.png"
    Image.new("RGB", (4, 4)).save(p)
    f, ui = make()
    f.open("tomfox")
    f.replies["tomfox"] = target(f)
    assert ui.send_image("tomfox", str(p))
    assert last(f).reply_to == ""


def test_bar_doesnt_catch_a_picked_gif():
    f, ui = make()
    f.favorites = [("cat-dance", "https://tenor.com/view/cat-dance-gif-1")]
    f.gif_button_shown = True
    f.open("tomfox")
    f.replies["tomfox"] = target(f)
    assert ui.send_favorite_gif("tomfox", "cat-dance")
    assert f.picked == ["cat-dance"] and not f.replies


def test_sent_message_that_isnt_a_reply_is_reported_but_still_counts_as_sent():
    f, ui = make()
    real = f.post_key

    def drop_bar_at_enter(vk):
        if vk == winapi.VK_RETURN:
            f.replies.clear()
        real(vk)
    f.post_key = drop_bar_at_enter
    assert ui.send("tomfox", "went out", reply_to=target(f))
    assert ui.last_send_status == "confirmed" and last(f).text == "went out"
    assert ui.last_reply["opened"] and not ui.last_reply["verified"]
    assert ui.last_reply["why"] == "the sent message isn't a reply"


# ------------------------------------------------------------------ prefix: the text rules
def test_prefix_goes_on_text():
    assert apply_prefix("[bot]", "hello") == "[bot] hello"
    assert apply_prefix("", "hello") == "hello"
    assert apply_prefix(None, "hello") == "hello"


def test_prefix_is_applied_once_whatever_calls_it():
    once = apply_prefix("[bot]", "hello")
    assert apply_prefix("[bot]", once) == once
    assert apply_prefix("[bot]", "[bot]") == "[bot]"
    assert apply_prefix("[bot]", "[bot]hello") == "[bot] [bot]hello"     # not the prefix as a word


@pytest.mark.parametrize("text", [
    "https://tenor.com/view/cat-dance-gif-123", "[GIF: cat-dance]", "[IMAGE: a red fox]",
    "[CARD: 12 | Weather: rain]", ""])
def test_prefix_leaves_gifs_and_markers_alone(text):
    assert apply_prefix("[bot]", text) == text


def test_text_with_a_link_in_it_still_gets_the_prefix():
    assert apply_prefix("[bot]", "look https://example.com/a") == "[bot] look https://example.com/a"


@pytest.mark.parametrize("text, plain", [
    ("[bot] hello there", "hello there"), ("hello there", "hello there"), ("[bot]", "[bot]"),
    ("[bots] hello", "[bots] hello"), ("said [bot] hello", "said [bot] hello")])
def test_strip_prefix(text, plain):
    assert strip_prefix("[bot]", text) == plain


def test_strip_prefix_reads_markdown_back_without_its_marks():
    assert strip_prefix("**bot**", "bot hello") == "hello"
    assert strip_prefix(":wave:", ":wave: hello") == "hello"
    assert strip_prefix("", "hello") == "hello"


@pytest.mark.parametrize("raw, stored", [
    ("  [bot]  ", "[bot]"), ("a\nb", "a b"), ("/shrug", "shrug"), ("", ""), ("x" * 60, "x" * 40)])
def test_prefix_is_stored_as_one_safe_line(raw, stored):
    assert clean_prefix(raw) == stored
    assert DiscordFriend(name="tomfox", prefix=raw).prefix == stored


def test_friend_prefix_matches_alias_and_id():
    fr = [DiscordFriend(name="tomfox", aliases=["Tommy"], user_id="42", prefix="[bot]"), DiscordFriend(name="lulu")]
    assert friend_prefix(fr, "TomFox") == friend_prefix(fr, "Tommy") == friend_prefix(fr, "42") == "[bot]"
    assert friend_prefix(fr, "lulu") == friend_prefix(fr, "nobody") == ""


# ------------------------------------------------------------------ prefix: on the wire
def test_custom_emoji_prefix_survives_the_autocomplete():
    """A prefix like :name: opens Discord's emoji popup, which swallows Enter unless Escape closes
    it. The sticky fake keeps it open to the end, the worst case."""
    f, ui = make()
    f.autocomplete_on = f.autocomplete_sticky = True
    assert ui.send("tomfox", apply_prefix(":wave:", "hi"), reply_to=target(f))
    assert last(f).text == ":wave: hi" and last(f).reply_to == target(f)


def test_box_that_cant_read_an_emoji_back_doesnt_fail_a_short_message():
    f, ui = make()
    f.emoji_box_hidden = True
    assert ui.send("tomfox", ":a_very_long_emoji_name_here: hi")
    assert last(f).text.endswith("hi")


def test_emoji_only_text_mismatch_still_fails():
    assert not C.texts_match(":long_emoji_name: hello there", "something else entirely")
    assert C.texts_match(":long_emoji_name: hi", "hi")
