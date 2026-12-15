"""The transcription caption: what it says and when it goes, where it shows, that it costs nothing
while hidden, and that it stays out of the cards' way. The wake word's boundary is in
voice/test_wake.py, against the real gate."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from connor import caption as cap
from connor.caption import (FINAL_WAIT_S, MARKER, MIN_FINAL_S, MIN_PAGE_S, PAGE_LINES, PAGED_LINES, READ_CPS, REPLY_CHUNK,
                            THROTTLE_S, VOICE_SOURCES, CaptionState, ReplyState, TranscriptCaption, paginate, prose, tail)
from connor.config import SettingsStore
from connor.hub import Hub
from connor.overlay import DesktopOverlay
from connor.vr import render

CORE = Path(__file__).resolve().parents[1] / "connor"


# --------------------------------------------------------------------------- what it says
def listening_then():
    st = CaptionState()
    st.set_listening(True, 0.0, press=False)
    return st


def test_listening_with_no_text_shows_only_the_marker():
    st = listening_then()
    assert st.view == (MARKER, "listening")


def test_whisper_gives_only_a_final_and_the_marker_waits_for_it():
    st = listening_then()
    st.set_hearing(True)
    st.set_listening(False, 5.0)
    assert st.view == (MARKER, "listening") and st.until == 5.0 + FINAL_WAIT_S
    st.set_final("turn it down", 6.0, 3.0)
    assert st.view == ("turn it down", "final") and st.until == 9.0
    st.expire(8.9)
    assert st.view is not None
    st.expire(9.0)
    assert st.view is None


def test_azure_partials_show_as_they_come_then_the_final():
    st = listening_then()
    st.partial("turn", 1.0)
    st.partial("turn it", 1.2)
    assert st.view == ("turn it", "partial") and st.until is None
    st.set_listening(False, 2.0)
    assert st.view == ("turn it", "partial")
    st.set_final("Turn it down.", 2.1, 3.0)
    assert st.view == ("Turn it down.", "final")


def test_nothing_heard_closes_at_once():
    st = listening_then()
    st.set_listening(False, 5.0)
    assert st.view is None and st.until is None


def test_a_held_key_reports_no_hearing_so_it_waits_then_closes_quietly():
    st = CaptionState()
    st.set_listening(True, 0.0, press=True)
    st.set_listening(False, 3.0)
    assert st.view == (MARKER, "listening")          # a final may be on its way
    st.expire(3.0 + FINAL_WAIT_S)
    assert st.view is None


def test_hearing_alone_opens_nothing():
    st = CaptionState()
    st.set_hearing(True)                             # the barge-in monitor while Connor speaks
    assert st.view is None and not st.heard


def test_the_reply_shortens_a_final_but_never_below_the_minimum():
    st = listening_then()
    st.set_final("hello", 10.0, 3.0)
    st.reply_started(10.2)
    assert st.until == 10.0 + MIN_FINAL_S
    st = listening_then()
    st.set_final("hello", 10.0, 3.0)
    st.reply_started(12.0)
    assert st.until == 12.0


def test_a_reply_changes_nothing_while_the_owner_is_still_talking():
    st = listening_then()
    st.partial("wait a", 1.0)
    st.reply_started(2.0)
    assert st.view == ("wait a", "partial") and st.until is None


def test_a_new_request_replaces_the_old_final():
    st = listening_then()
    st.set_final("first", 1.0, 3.0)
    st.set_listening(False, 1.1)
    st.set_listening(True, 2.0)
    assert st.view == (MARKER, "listening") and st.until is None


def test_a_late_final_during_the_next_request_goes_back_to_the_marker():
    st = listening_then()
    st.set_final("first", 1.0, 3.0)
    st.expire(4.0)
    assert st.view == (MARKER, "listening") and st.listening


def test_partials_with_no_final_end_on_their_own():
    st = CaptionState()
    st.partial("a word", 1.0)                        # nothing said it was listening
    st.expire(1.0 + FINAL_WAIT_S)
    assert st.view is None


def test_tail_keeps_the_newest_words():
    long = " ".join(f"w{i}" for i in range(200))
    t = tail(long)
    assert t.startswith("…w") and t.endswith("w199") and len(t) <= cap.MAX_CHARS + 1
    assert tail("  a   b ") == "a b"
    assert tail("x" * 500).endswith("x") and len(tail("x" * 500)) == cap.MAX_CHARS + 1


def test_a_card_holds_what_was_said_and_gives_it_back_if_none_comes():
    st = listening_then()
    st.set_final("hello", 10.0, 3.0)
    st.hold()
    assert st.until is None
    st.reply_started(11.0)                           # the voice starting changes nothing now
    st.expire(99.0)
    assert st.until is None and st.view == ("hello", "final")
    st.release(50.0)
    assert st.until == 50.0
    st = listening_then()
    st.set_final("hello", 10.0, 3.0)
    st.hold()
    st.release(10.2)
    assert st.until == 10.0 + MIN_FINAL_S


def test_hold_leaves_live_text_alone():
    st = listening_then()
    st.partial("wait a", 1.0)
    st.set_listening(False, 2.0)
    until = st.until
    st.hold()
    assert st.until == until


# --------------------------------------------------------------------------- what the reply says
def test_prose_reads_as_speech_does():
    md = "# Title\n\n**Bold** and *soft* words.\n\n- one\n- two\n\n[a link](https://example.org/x) and `code`.\n\n---\n\n| a | b |\n"
    out = prose(md)
    for mark in ("#", "*", "`", "](", "https", "---", "|"):
        assert mark not in out, mark
    assert out.splitlines()[:2] == ["Title", "Bold and soft words."] and "one\ntwo" in out and "a link and code." in out


def test_prose_drops_code_and_lines_with_no_words():
    assert "print" not in prose("Here:\n```python\nprint('x')\n```\nDone.")
    assert "print" not in prose("Here:\n```python\nprint('x')")          # a block still arriving
    assert prose("Fine.\n\n---\n\n🙂\n\nNext.") == "Fine.\nNext."
    assert prose("Fine.\n\n\n   \nNext.") == "Fine.\nNext."               # no blank lines to waste the six on


def test_a_link_still_arriving_shows_nothing_of_itself():
    assert prose("See [the guide](https://exam") == "See"
    assert prose("See [the gui") == "See"
    assert prose("See [the guide](https://example.org) now") == "See the guide now"


SENTENCES = ["The quick brown fox jumps over the lazy dog near the riverbank.",
             "Meanwhile the owl watches from a tall pine tree, thinking about breakfast!",
             "Is anybody going to wake the sleepy badger up before noon?",
             "Nobody answers, so the badger sleeps on through the whole bright morning."]


def long_reply(n=1200):
    """A reply of about `n` characters, in sentences."""
    out, i = [], 0
    while len(" ".join(out)) < n:
        out.append(SENTENCES[i % len(SENTENCES)] + " " * (i % 2))
        i += 1
    return " ".join(s.strip() for s in out)


def squash(text):
    return "".join(text.split())


def test_a_short_reply_is_one_page_with_no_marker():
    assert paginate("It is ten past three.") == [("It is ten past three.", 0, 17)]
    r = ReplyState()
    r.open("t")
    r.finish("It is ten past three.")
    assert r.text == "It is ten past three." and r.marker is None and len(r.pages) == 1
    assert paginate("") == [] and paginate("  \n ") == []


def test_a_reply_that_fits_the_card_is_not_paged():
    text = "\n".join(f"line number {i} of the answer" for i in range(PAGE_LINES))
    assert len(paginate(text)) == 1                                # six lines: it all fits
    assert len(paginate(text + "\nand one line more")) > 1


def test_a_long_reply_is_pages_of_whole_sentences_that_cover_all_of_it():
    text = long_reply(1200)
    cols = cap._reply_cols()
    pages = paginate(text)
    assert len(text) >= 1200 and len(pages) >= 4
    assert squash("".join(t for t, _, _ in pages)) == squash(text)                 # nothing is cut
    for t, _, _ in pages:
        assert cap._lines(t, cols) <= PAGED_LINES and t.endswith((".", "!", "?"))  # whole sentences
    assert [p[1] for p in pages][0] == 0 and [p[2] for p in pages][-1] == len(squash(text))
    assert all(a[2] == b[1] for a, b in zip(pages, pages[1:]))                    # offsets run on, with no gap


def test_a_page_is_never_longer_than_the_card_in_the_headset():
    """Every page, drawn by the headset's own wrap: no ellipsis, no line past the box."""
    f = render.font(render.REPLY_FONT)
    inner = render.TRANSCRIPT_W - 2 * render.TRANSCRIPT_PAD - 10
    for n in (300, 700, 1200, 3000):
        for t, _, _ in paginate(long_reply(n)):
            lines = render._wrap(t, f, inner, 99)
            assert len(lines) <= PAGED_LINES and not any(ln.endswith("…") for ln in lines), t
            assert all(render.TRANSCRIPT_PAD + 10 + f.getlength(ln) <= render.TRANSCRIPT_W - 4 for ln in lines), t   # inside the bevel


def test_one_sentence_longer_than_a_page_is_split_between_words():
    sentence = " ".join(f"word{i}" for i in range(150)) + "."
    pages = paginate(sentence)
    assert len(pages) >= 4 and squash("".join(t for t, _, _ in pages)) == squash(sentence)
    assert all(cap._lines(t, cap._reply_cols()) <= PAGED_LINES for t, _, _ in pages)
    assert all(not t.startswith(("rd", "ord")) and " " in t for t, _, _ in pages[:-1])         # words are whole
    assert [w for t, _, _ in pages for w in t.split()] == sentence.split()


def test_a_word_longer_than_a_page_is_still_shown_whole_over_pages():
    pages = paginate("x" * 700 + " and the end.")
    assert squash("".join(t for t, _, _ in pages)) == "x" * 700 + "andtheend."
    assert all(cap._lines(t, cap._reply_cols()) <= PAGED_LINES for t, _, _ in pages)


def test_the_reply_reads_in_chunks_not_every_delta():
    r = ReplyState()
    r.open("t")
    changes = sum(r.feed("ab ") for _ in range(100))
    assert 0 < changes <= 300 // REPLY_CHUNK
    assert not ReplyState().feed("no turn is open, so this goes nowhere " * 4)


def test_a_long_reply_is_still_read_as_it_streams_and_in_far_fewer_reads_than_deltas(monkeypatch):
    reads = []
    real = cap.paginate
    monkeypatch.setattr(cap, "paginate", lambda t, *a: reads.append(len(t)) or real(t, *a))
    r = ReplyState()
    r.open("t")
    text = long_reply(6000)
    for i in range(0, len(text), 10):
        r.feed(text[i:i + 10])
    assert len(reads) <= 1500 // REPLY_CHUNK + 40 and r.pages and len(text) > 5000    # 600 deltas; nothing stops at 1,440
    r.finish(text)
    assert squash("".join(t for t, _, _ in r.pages)) == squash(cap.prose(text))


def test_the_page_follows_where_the_voice_is():
    r = ReplyState()
    r.open("t")
    r.finish(long_reply(1200), 0.0)
    pages = r.pages
    assert len(pages) >= 4 and r.page == 0 and r.marker == f"1 / {len(pages)}"
    seen = [r.text]
    for i, (_, start, end) in enumerate(pages):
        assert r.speech_at(start, float(i)) is (i > 0)                              # the page's first sentence
        assert not r.speech_at(start + 1, float(i))                                 # a later one on it changes nothing
        seen.append(r.text)
    assert seen[1:] == [t for t, _, _ in pages] and r.marker == f"{len(pages)} / {len(pages)}"
    assert not r.speech_at(10 ** 6, 99.0) and r.page == len(pages) - 1             # past the end: the last page


def test_a_voice_that_comes_before_the_text_is_not_lost():
    r = ReplyState()
    r.open("t")
    assert not r.speech_at(0, 1.0)
    r.finish(long_reply(900), 1.5)
    assert r.page == 0
    r2 = ReplyState()
    r2.open("t")
    r2.speech_at(10 ** 6, 1.0)                                                      # said before anything is read
    r2.finish(long_reply(900), 2.0)
    assert r2.page == len(r2.pages) - 1


def test_without_a_voice_the_pages_go_by_reading_speed_and_the_last_one_stays():
    r = ReplyState()
    r.open("t", spoken=False)
    r.finish(long_reply(900), 10.0)
    r.settle(False, 10.0, 3.0)
    n = len(r.pages)
    assert n >= 3 and r.until is None
    t = 10.0
    for i in range(n - 1):
        due = r.due()
        assert due == pytest.approx(t + max(MIN_PAGE_S, len(r.text) / READ_CPS)) and due >= t + MIN_PAGE_S
        assert not r.tick(due - 0.01, 3.0) and r.page == i
        assert r.tick(due, 3.0) and r.page == i + 1
        t = due
    assert r.due() is None and r.until == t + 3.0                                   # the last page stays its usual time


def test_a_short_page_still_takes_the_minimum():
    r = ReplyState()
    r.open("t", spoken=False)
    r.finish("One.\n" + "A bit more words to fill the lines of this card here. " * 8, 0.0)
    assert len(r.pages) > 1 and r.due() >= MIN_PAGE_S


def test_a_voice_that_stops_short_leaves_the_rest_to_the_clock():
    """TTS failed halfway: the sentences after it never play, so nothing says the last pages are up."""
    r = ReplyState()
    r.open("t")
    r.finish(long_reply(1200), 0.0)
    r.settle(True, 0.0, 3.0)
    assert r.due() is None                                                          # the voice leads
    r.speech_at(r.pages[1][1], 5.0)
    r.settle(False, 6.0, 3.0)                                                       # it ended on the second page
    assert r.until is None and r.page == 1 and r.due() is not None
    while r.due() is not None:
        r.tick(r.due(), 3.0)
    assert r.page == len(r.pages) - 1 and r.until is not None


def test_while_the_voice_speaks_the_clock_does_not_page():
    r = ReplyState()
    r.open("t")
    r.finish(long_reply(1200), 0.0)
    r.settle(True, 0.0, 3.0)
    assert r.due() is None and not r.tick(1e9, 3.0) and r.page == 0


def test_the_reply_finishes_on_what_chat_done_says():
    r = ReplyState()
    r.open("t")
    r.feed("Short")                                  # under a chunk: nothing read yet
    assert r.text == ""
    r.finish("Short **and** done.")
    assert r.text == "Short and done." and r.done


@pytest.mark.parametrize("order", ["done first", "speech first"])
def test_its_time_starts_when_both_the_turn_and_the_voice_are_over(order):
    r = ReplyState()
    r.open("t")
    r.settle(True, 1.0, 3.0)                         # not done: nothing
    r.settle(False, 2.0, 3.0)                        # a pause between sentences: nothing
    assert r.until is None
    if order == "done first":                        # a short reply: `speaking` hasn't risen yet
        r.finish("Hi.")
        r.settle(False, 3.0, 3.0)
        assert r.until == 6.0
        r.settle(True, 3.1, 3.0)
        assert r.until is None
    else:
        r.finish("Hi.")
        r.settle(True, 3.0, 3.0)
    r.settle(False, 9.0, 3.0)
    assert r.until == 12.0


# --------------------------------------------------------------------------- the service
class FakeVr:
    def __init__(self):
        self.connected = True
        self.shown, self.hides = [], 0
        self.takes = True                        # False: the headset refuses the upload

    async def caption_show_confirmed(self, img):
        self.shown.append(img)
        return self.takes

    def caption_hide(self):
        self.hides += 1


class Core:
    def __init__(self, tmp, **overlay):
        self.hub = Hub()
        self.hub.bind_loop(asyncio.get_running_loop())
        self.settings = SettingsStore(tmp / "settings.json")
        if overlay:
            self.settings.update({"overlay": overlay})
        self.services = {}
        self.events = []
        self.hub.on_event(lambda t, d: self.events.append((t, json.loads(json.dumps(d)))))

    def caption_events(self):
        return [(t, d) for t, d in self.events if t.startswith("overlay.caption")]

    def texts(self):
        return [d["text"] for t, d in self.caption_events() if t == "overlay.caption"]


async def make(tmp_path, **overlay):
    core = Core(tmp_path, **overlay)
    cards = DesktopOverlay(core)
    await cards.start()
    core.services["overlay"] = cards
    svc = TranscriptCaption(core)
    await svc.start()
    core.services["caption"] = svc
    return core, svc


async def settle(n=4):
    for _ in range(n):
        await asyncio.sleep(0.005)


async def speak(core, text="turn it down"):
    await core.hub.set_state(listening=True, continuous=True)
    await core.hub.emit("stt.partial", {"text": text})
    await settle()


async def enter_vr(core, **status):
    vr = core.services["vr"] = FakeVr()
    await core.hub.set_state(vr={"connected": True, **status})
    await settle()
    return vr


REPLY = "It is ten past three in the afternoon."


async def asked(core, text="what time is it", turn="t1", source="continuous", spoken=True):
    """A voice request up to the start of its turn, as the voice and agent services send it."""
    await core.hub.set_state(listening=True, continuous=True, hearing=True)
    await core.hub.set_state(listening=False, continuous=False, hearing=False)
    await core.hub.emit("stt.final", {"text": text, "engine": "azure", "ms": 1})
    await core.hub.emit("chat.user", {"turn_id": turn, "text": text, "source": source, "spoken": spoken, "images": []})
    await settle()


async def says(core, text=REPLY, turn="t1"):
    await core.hub.emit("chat.delta", {"turn_id": turn, "text": text})
    await asyncio.sleep(THROTTLE_S + 0.05)


async def done(core, text=REPLY, turn="t1", **more):
    await core.hub.emit("chat.done", {"turn_id": turn, "text": text, **more})
    await settle()


def replies(core):
    return [d.get("reply") for t, d in core.caption_events() if t == "overlay.caption"]


async def test_a_quiet_session_shows_the_marker_and_closes(tmp_path):
    core, svc = await make(tmp_path)
    await core.hub.set_state(listening=True, continuous=True)
    await settle()
    assert core.caption_events() == [("overlay.caption", {"text": MARKER, "state": "listening"})]
    await core.hub.set_state(listening=False, continuous=False)
    await settle()
    assert core.caption_events()[-1] == ("overlay.caption.hide", {"reason": "done"})
    assert svc.idle
    await svc.stop()


async def test_a_final_stays_its_time_and_then_goes(tmp_path):
    core, svc = await make(tmp_path, transcription_seconds=0.05)
    await core.hub.set_state(listening=True, continuous=True, hearing=True)
    await core.hub.set_state(listening=False, continuous=False, hearing=False)
    await core.hub.emit("stt.final", {"text": "what time is it", "engine": "whisper", "ms": 90})
    await settle()
    assert core.caption_events()[-1] == ("overlay.caption", {"text": "what time is it", "state": "final"})
    await asyncio.sleep(0.09)
    assert core.caption_events()[-1][0] == "overlay.caption.hide" and svc.idle
    await svc.stop()


async def test_the_reply_ends_it_sooner(tmp_path):
    core, svc = await make(tmp_path, transcription_seconds=30)
    svc.state.min_final_s = 0.0
    await speak(core)
    await core.hub.set_state(listening=False, continuous=False)
    await core.hub.emit("stt.final", {"text": "hello", "engine": "azure", "ms": 1})
    await core.hub.set_state(speaking=True)
    await asyncio.sleep(0.03)
    assert core.caption_events()[-1][0] == "overlay.caption.hide"
    await core.hub.set_state(speaking=False)
    await svc.stop()


async def test_a_reply_with_speech_off_ends_it_too(tmp_path):
    core, svc = await make(tmp_path, transcription_seconds=30)
    svc.state.min_final_s = 0.0
    await speak(core)
    await core.hub.set_state(listening=False, continuous=False)
    await core.hub.emit("stt.final", {"text": "hello", "engine": "azure", "ms": 1})
    await core.hub.emit("chat.done", {"turn_id": "t1", "text": "hi"})
    await asyncio.sleep(0.03)
    assert core.caption_events()[-1][0] == "overlay.caption.hide"
    await svc.stop()


async def test_only_changed_text_goes_out_at_about_four_a_second(tmp_path):
    core, svc = await make(tmp_path)
    await core.hub.set_state(listening=True, continuous=True)
    await settle()
    for i in range(50):
        await core.hub.emit("stt.partial", {"text": f"word {i}"})
        await asyncio.sleep(0.01)
    assert len(core.texts()) <= 1 + 0.75 / THROTTLE_S + 1, core.texts()
    await asyncio.sleep(THROTTLE_S + 0.05)
    assert core.texts()[-1] == "word 49"             # the newest is never lost to the limit
    n = len(core.texts())
    for _ in range(10):
        await core.hub.emit("stt.partial", {"text": "word 49"})
    await asyncio.sleep(THROTTLE_S + 0.05)
    assert len(core.texts()) == n
    await svc.stop()


async def test_a_headset_that_refuses_the_upload_hides_it_and_the_next_stage_goes_again(tmp_path):
    """`_sent` is what the headset has confirmed: a refused upload is no "already shown", or the final that
    was refused would never be sent again, and the old marker would stay up under it."""
    core, svc = await make(tmp_path)
    vr = await enter_vr(core, hmd_worn=True)
    await core.hub.set_state(listening=True, continuous=True)
    await settle()
    assert len(vr.shown) == 1 and svc._sent == ((MARKER, "listening"), None) and vr.hides == 0   # the marker is up
    vr.takes = False
    await asyncio.sleep(THROTTLE_S + 0.05)
    await core.hub.emit("stt.partial", {"text": "turn it"})
    await settle()
    assert len(vr.shown) == 2 and svc._sent is None and svc._pending is None   # not "already shown"
    assert vr.hides == 1                                   # what the headset still shows is an older stage
    vr.takes = True
    await core.hub.emit("stt.final", {"text": "turn it down", "engine": "azure", "ms": 1})
    await settle()
    assert len(vr.shown) == 3 and svc._sent is not None and svc._sent[0][1] == "final"
    await asyncio.sleep(THROTTLE_S + 0.05)
    await core.hub.emit("stt.final", {"text": "turn it down", "engine": "azure", "ms": 1})
    await settle()
    assert len(vr.shown) == 3                              # confirmed, so the same stage is not sent twice
    await svc.stop()


async def test_the_same_stage_is_sent_again_after_a_refusal(tmp_path):
    core, svc = await make(tmp_path)
    vr = await enter_vr(core, hmd_worn=True)
    vr.takes = False
    await speak(core)
    vr.takes = True
    svc._update()                                           # nothing changed: the throttle's flush sends it
    await asyncio.sleep(THROTTLE_S + 0.1)
    assert len(vr.shown) == 2 and svc._sent is not None
    await svc.stop()


async def test_an_upload_still_in_flight_is_not_started_twice(tmp_path):
    core, svc = await make(tmp_path)
    vr = await enter_vr(core, hmd_worn=True)
    gate = asyncio.Event()
    real = vr.caption_show_confirmed

    async def slow(img):
        await gate.wait()
        return await real(img)
    vr.caption_show_confirmed = slow
    await core.hub.set_state(listening=True, continuous=True)
    await settle()
    assert svc._sent is None and svc._pending is not None   # not confirmed yet
    svc._update()
    svc._update()
    gate.set()
    await settle()
    assert len(vr.shown) == 1 and svc._sent is not None and svc._pending is None
    await svc.stop()


async def test_a_final_does_not_wait_for_the_limit(tmp_path):
    core, svc = await make(tmp_path)
    await speak(core)
    await core.hub.emit("stt.final", {"text": "done", "engine": "azure", "ms": 1})
    await settle(2)
    assert core.texts()[-1] == "done"
    await svc.stop()


async def test_no_engine_is_assumed(tmp_path):
    """Partials from a local engine work the same as Azure's: the caption never reads `engine`."""
    core, svc = await make(tmp_path)
    await core.hub.set_state(listening=True, continuous=True)
    await core.hub.emit("stt.partial", {"text": "live words"})
    await core.hub.emit("stt.final", {"text": "live words now", "engine": "parakeet_gpu", "ms": 1})
    await settle()
    assert core.texts()[-1] == "live words now"
    await svc.stop()


async def test_it_says_the_transcript_and_nothing_else(tmp_path):
    core, svc = await make(tmp_path)
    await speak(core)
    await core.hub.emit("stt.final", {"text": "hello", "engine": "azure", "ms": 1234})
    await settle()
    for t, d in core.caption_events():
        assert t != "overlay.caption" or set(d) == {"text", "state"}
    assert not any(t == "notify" for t, _ in core.events)      # the voice never reads it
    await svc.stop()


# --------------------------------------------------------------------------- where it shows
async def test_in_vr_it_goes_to_the_headset_and_not_the_desktop(tmp_path):
    core, svc = await make(tmp_path)
    vr = await enter_vr(core, hmd_worn=True)
    await speak(core)
    await settle(10)
    assert svc.place == "vr" and len(vr.shown) == 1 and not core.caption_events()
    assert vr.shown[0].size == (render.TRANSCRIPT_W, render.TRANSCRIPT_H)
    await svc.stop()


async def test_headset_off_counts_as_desktop_like_cards(tmp_path):
    core, svc = await make(tmp_path)
    vr = await enter_vr(core, hmd_worn=False)
    await speak(core)
    await asyncio.sleep(THROTTLE_S + 0.05)
    assert svc.place == "desktop" and core.texts() == [MARKER, "turn it down"] and not vr.shown
    assert "desktop_when_headset_off" not in type(core.settings.s.overlay).model_fields      # always so: not a setting
    await svc.stop()


async def test_putting_the_headset_on_moves_it_and_the_desktop_clears(tmp_path):
    core, svc = await make(tmp_path)
    await speak(core)
    vr = await enter_vr(core, hmd_worn=True)
    await settle(10)
    assert svc.place == "vr" and len(vr.shown) == 1
    assert core.caption_events()[-1] == ("overlay.caption.hide", {"reason": "vr"})
    vr.connected = False
    await core.hub.set_state(vr={"connected": False})
    await settle(10)
    assert svc.place == "desktop" and vr.hides == 1 and core.texts()[-1] == "turn it down"
    await svc.stop()


async def test_vr_ends_with_a_hide_and_draws_nothing_after(tmp_path):
    core, svc = await make(tmp_path, transcription_seconds=0.03)
    vr = await enter_vr(core, hmd_worn=True)
    await speak(core)
    await core.hub.set_state(listening=False, continuous=False)
    await core.hub.emit("stt.final", {"text": "hello", "engine": "azure", "ms": 1})
    await asyncio.sleep(0.08)
    assert vr.hides == 1 and svc.idle
    await svc.stop()


@pytest.mark.parametrize("in_vr", [False, True])
async def test_caption_off_shows_nothing_in_either_place(tmp_path, monkeypatch, in_vr):
    drawn = []
    monkeypatch.setattr(render, "transcript", lambda *a: drawn.append(a) or render.Image.new("RGBA", (4, 4)))
    core, svc = await make(tmp_path, caption="off")
    vr = await enter_vr(core, hmd_worn=in_vr)
    await speak(core)
    await settle(10)
    assert svc.place is None and svc.idle and not drawn and not vr.shown and not core.caption_events()
    await svc.stop()


async def test_turning_it_off_takes_it_away(tmp_path):
    core, svc = await make(tmp_path)
    await speak(core)
    core.settings.update({"overlay": {"caption": "off"}})
    await settle()
    assert core.caption_events()[-1] == ("overlay.caption.hide", {"reason": "off"}) and svc.idle
    await svc.stop()


async def test_a_stale_render_never_reaches_the_headset(tmp_path):
    core, svc = await make(tmp_path)
    vr = await enter_vr(core, hmd_worn=True)
    await speak(core)                                # a render is running...
    svc.clear()                                      # ...and it's gone by the time it lands
    await settle(10)
    assert len(vr.shown) <= 1 and svc.idle
    await svc.stop()


# --------------------------------------------------------------------------- the reply: which turns
@pytest.mark.parametrize("source", ["ptt", "continuous", "wake", "voice", "webspeech"])
@pytest.mark.parametrize("spoken", [True, False])
async def test_a_reply_to_voice_shows_spoken_or_not(tmp_path, source, spoken):
    core, svc = await make(tmp_path)
    await asked(core, source=source, spoken=spoken)
    await says(core)
    assert replies(core)[-1] == REPLY and core.texts()[-1] == "what time is it"
    await svc.stop()


@pytest.mark.parametrize("source,spoken,shows", [
    ("hermes", True, True),       # a late result, read aloud
    ("hermes", False, False),     # Hermes asking Connor something over the bridge, in silence
    ("vr", True, True),           # a photo Connor asks about by itself
    ("vr", False, False),
    ("ui", False, False),         # typed
    ("ui", True, False),          # typed, with speech on: it's in Chat, where it was typed
    ("discord", True, False),     # nothing sends these; a source nobody listed stays out
    ("persona", True, False),
    (None, True, False),
])
async def test_other_turns(tmp_path, source, spoken, shows):
    core, svc = await make(tmp_path)
    await core.hub.emit("chat.user", {"turn_id": "t1", "text": "x", "source": source, "spoken": spoken, "images": []})
    await says(core)
    await done(core)
    assert bool(core.caption_events()) is shows
    if not shows:
        assert svc.idle
    await svc.stop()


async def test_a_turn_connor_starts_shows_alone(tmp_path):
    core, svc = await make(tmp_path)
    await core.hub.emit("chat.user", {"turn_id": "t1", "text": "Hermes finished", "source": "hermes", "spoken": True})
    await says(core)
    assert core.caption_events()[-1] == ("overlay.caption", {"text": "", "state": "", "reply": REPLY})
    await svc.stop()


async def test_a_turn_connor_starts_does_not_sit_under_an_older_question(tmp_path):
    core, svc = await make(tmp_path)
    await speak(core)
    await core.hub.set_state(listening=False, continuous=False)
    await core.hub.emit("stt.final", {"text": "older", "engine": "azure", "ms": 1})
    await core.hub.emit("chat.user", {"turn_id": "t1", "text": "x", "source": "hermes", "spoken": True})
    await says(core)
    assert core.caption_events()[-1][1]["text"] == "" and core.caption_events()[-1][1]["reply"] == REPLY
    await svc.stop()


async def test_someone_elses_deltas_show_nothing(tmp_path):
    core, svc = await make(tmp_path)
    await asked(core)
    await says(core, turn="other")
    await core.hub.emit("chat.tool", {"turn_id": "t1", "tool_id": "x", "name": "weather", "status": "running"})
    await settle()
    assert not any(replies(core))
    await svc.stop()


def test_tool_activity_is_not_read():
    assert not any(e.startswith("chat.tool") for e in cap.EVENTS)


def test_every_voice_turn_has_a_source_that_is_listed():
    voice = (CORE / "voice" / "service.py").read_text(encoding="utf-8")
    assert '"source": "ptt"' in voice and '"source": "continuous"' in voice
    assert '_deliver_utterance(text, engine, ms, "wake")' in (CORE / "voice" / "wake_mode.py").read_text(encoding="utf-8")
    assert 'meta.get("source", "voice")' in (CORE / "agent" / "service.py").read_text(encoding="utf-8")
    assert 'STREAM_ENGINES = ("azure", "webspeech")' in voice            # ingest_transcript's source is the engine
    assert {"ptt", "continuous", "wake", "voice", "azure", "webspeech"} <= VOICE_SOURCES


def test_no_turn_comes_from_discord_or_persona():
    """Only Hermes starts turns from a module, so they can never reach chat.user."""
    hits = {p.relative_to(CORE / "modules").parts[0] for p in (CORE / "modules").rglob("*.py")
            if "agent.submit(" in p.read_text(encoding="utf-8")}
    assert hits == {"hermes"}


# --------------------------------------------------------------------------- the reply: how long
async def test_what_was_said_waits_for_a_slow_reply_and_stays_with_it(tmp_path):
    core, svc = await make(tmp_path, transcription_seconds=0.05)
    await asked(core)
    await asyncio.sleep(0.12)                        # thinking, past its own time
    assert not any(t == "overlay.caption.hide" for t, _ in core.caption_events())
    await says(core)
    assert core.caption_events()[-1] == ("overlay.caption", {"text": "what time is it", "state": "final", "reply": REPLY})
    await svc.stop()


async def test_a_spoken_reply_stays_through_speech_then_its_time(tmp_path):
    core, svc = await make(tmp_path, transcription_seconds=0.05)
    await asked(core)
    await core.hub.set_state(speaking=True)
    await says(core)
    await done(core)
    await asyncio.sleep(0.12)                        # chat.done long gone: Connor is still talking
    assert not any(t == "overlay.caption.hide" for t, _ in core.caption_events()) and svc.place == "desktop"
    await core.hub.set_state(speaking=False)
    await asyncio.sleep(0.02)
    assert svc.place == "desktop"                    # its time has only just begun
    await asyncio.sleep(0.08)
    assert core.caption_events()[-1] == ("overlay.caption.hide", {"reason": "done"}) and svc.idle
    await svc.stop()


async def test_a_short_reply_is_done_before_the_voice_starts(tmp_path):
    """Reply.close queues the only sentence, and `speaking` lands a tick after chat.done."""
    core, svc = await make(tmp_path, transcription_seconds=0.05)
    await asked(core)
    await done(core, "Hi.")
    await core.hub.set_state(speaking=True)
    await asyncio.sleep(0.12)
    assert svc.place == "desktop"
    await core.hub.set_state(speaking=False)
    await asyncio.sleep(0.1)
    assert core.caption_events()[-1][0] == "overlay.caption.hide" and svc.idle
    await svc.stop()


async def test_a_pause_between_sentences_does_not_start_its_time(tmp_path):
    core, svc = await make(tmp_path, transcription_seconds=0.03)
    await asked(core)
    await core.hub.set_state(speaking=True)
    await says(core)
    await core.hub.set_state(speaking=False)         # a tool is running; more to come
    await asyncio.sleep(0.08)
    assert svc.place == "desktop" and svc.reply.turn == "t1"
    await svc.stop()


async def test_with_speech_off_it_goes_after_chat_done(tmp_path):
    core, svc = await make(tmp_path, transcription_seconds=0.05)
    await asked(core, spoken=False)
    await says(core)
    await done(core)
    assert svc.place == "desktop"
    await asyncio.sleep(0.1)
    assert core.caption_events()[-1][0] == "overlay.caption.hide" and svc.idle
    await svc.stop()


async def test_a_turn_of_tools_alone_lets_what_was_said_go(tmp_path):
    core, svc = await make(tmp_path, transcription_seconds=30)
    svc.state.min_final_s = 0.0
    await asked(core)
    await done(core, "")
    await asyncio.sleep(0.03)
    assert core.caption_events()[-1][0] == "overlay.caption.hide" and svc.idle and not any(replies(core))
    await svc.stop()


# --------------------------------------------------------------------------- the reply: what ends it
@pytest.mark.parametrize("state", [{"listening": True}, {"listening": True, "continuous": True}])
async def test_a_press_a_wake_or_a_barge_in_clears_both_at_once(tmp_path, state):
    core, svc = await make(tmp_path)
    await asked(core)
    await core.hub.set_state(speaking=True)
    await core.hub.emit("chat.delta", {"turn_id": "t1", "text": REPLY})
    await asyncio.sleep(THROTTLE_S + 0.02)
    await core.hub.emit("chat.delta", {"turn_id": "t1", "text": " " + REPLY})      # the limit is running...
    await core.hub.set_state(**state)                # ...and this doesn't wait for it
    await settle(2)
    assert core.caption_events()[-1] == ("overlay.caption", {"text": MARKER, "state": "listening"})
    await core.hub.set_state(speaking=False)
    await svc.stop()


async def test_a_turn_still_streaming_after_a_press_stays_gone(tmp_path):
    """A held key stops the speech, not the turn: it runs until the next request cancels it."""
    core, svc = await make(tmp_path)
    await asked(core)
    await core.hub.set_state(listening=True)
    await says(core)
    assert not any(replies(core))
    await done(core)
    assert not any(replies(core))
    await core.hub.set_state(listening=False)
    await svc.stop()


async def test_a_request_said_in_one_breath_with_the_wake_word_clears_it_too(tmp_path):
    """Transcription detection: no `listening` rises, the final is the first anyone hears of it."""
    core, svc = await make(tmp_path)
    await asked(core, source="wake")
    await says(core)
    await core.hub.emit("stt.final", {"text": "and tomorrow", "engine": "whisper", "ms": 1})
    await settle()
    assert core.caption_events()[-1] == ("overlay.caption", {"text": "and tomorrow", "state": "final"})
    await svc.stop()


async def test_an_interrupted_turn_closes_it(tmp_path):
    core, svc = await make(tmp_path)
    await asked(core)
    await says(core)
    await done(core, REPLY, interrupted=True)
    assert core.caption_events()[-1][0] == "overlay.caption.hide" and svc.idle
    await svc.stop()


async def test_an_old_turn_cut_off_by_a_new_request_leaves_the_new_request_alone(tmp_path):
    """The new final comes first; only then does the submit cancel the old turn, which says so."""
    core, svc = await make(tmp_path, transcription_seconds=30)
    await asked(core)
    await says(core)
    await core.hub.set_state(listening=True, continuous=True, hearing=True)
    await core.hub.set_state(listening=False, continuous=False, hearing=False)
    await core.hub.emit("stt.final", {"text": "new request", "engine": "azure", "ms": 1})
    until = svc.state.until
    await done(core, REPLY, interrupted=True)        # t1
    await core.hub.emit("chat.user", {"turn_id": "t2", "text": "new request", "source": "continuous", "spoken": True})
    await settle()
    assert svc.state.final and svc.state.text == "new request" and svc.reply.turn == "t2" and until is not None
    assert not any(t == "overlay.caption.hide" for t, _ in core.caption_events())
    await svc.stop()


async def test_an_error_turn_closes_quietly(tmp_path):
    core, svc = await make(tmp_path, transcription_seconds=30)
    await asked(core)
    await says(core)
    n = len(replies(core))
    await core.hub.emit("chat.error", {"turn_id": "t1", "error": "Something went wrong", "detail": ""})
    await settle()
    assert core.caption_events()[-1][0] == "overlay.caption.hide" and svc.idle and len(replies(core)) == n
    await svc.stop()


async def test_an_error_before_any_text_closes_too(tmp_path):
    core, svc = await make(tmp_path, transcription_seconds=30)
    await asked(core)
    await core.hub.emit("chat.error", {"turn_id": "t1", "error": "no key", "detail": ""})
    await settle()
    assert core.caption_events()[-1][0] == "overlay.caption.hide" and svc.idle
    await svc.stop()


async def test_another_turns_error_changes_nothing(tmp_path):
    core, svc = await make(tmp_path)
    await asked(core)
    await core.hub.emit("chat.error", {"turn_id": "other", "error": "x", "detail": ""})
    await settle()
    assert svc.reply.turn == "t1" and svc.place == "desktop"
    await svc.stop()


async def test_answering_a_confirmation_lets_the_turn_go_on_showing(tmp_path):
    core, svc = await make(tmp_path)
    await asked(core)
    await says(core)
    core.hub.pending_confirm = lambda: object()      # the turn has asked, and waits for a yes
    await core.hub.set_state(listening=True, continuous=True)
    await settle()
    assert core.caption_events()[-1] == ("overlay.caption", {"text": MARKER, "state": "listening"})
    await core.hub.set_state(listening=False, continuous=False)
    await core.hub.emit("stt.final", {"text": "yes", "engine": "azure", "ms": 1})
    core.hub.pending_confirm = lambda: None
    await says(core, "All right, that went out to them just now.")
    assert replies(core)[-1] == "All right, that went out to them just now."
    await svc.stop()


async def test_pages_after_a_confirmation_follow_speech_counted_from_the_start_of_the_turn(tmp_path, monkeypatch):
    """One speech Reply per turn: its offsets keep counting through the text a confirmation wiped."""
    monkeypatch.setattr(cap, "THROTTLE_S", 0.0)
    core, svc = await make(tmp_path, transcription_seconds=30)
    await asked(core)
    await core.hub.set_state(speaking=True)
    before = long_reply(500)
    await says(core, before)
    skipped = len("".join(before.split()))           # what the voice has counted when the confirmation comes
    core.hub.pending_confirm = lambda: object()
    await core.hub.set_state(listening=True, continuous=True)
    await settle()
    await core.hub.set_state(listening=False, continuous=False)
    await core.hub.emit("stt.final", {"text": "yes", "engine": "azure", "ms": 1})
    core.hub.pending_confirm = lambda: None
    after = long_reply(1200).replace("quick", "slow")      # another text, so a mix-up shows
    await says(core, after)
    await done(core, after)
    pages = svc.reply.pages
    assert len(pages) >= 4 and svc.reply.base == skipped and pages[0][0] != before
    for i, (text, start, _) in enumerate(pages[1:], 1):
        await core.hub.emit("speech.sentence", {"turn_id": "t1", "offset": skipped + start + 3})
        await settle()
        assert svc.reply.page == i and pages_sent(core)[-1] == (text, f"{i + 1} / {len(pages)}")
    shown, n = svc.reply.page, len(core.caption_events())
    for offset in (0, skipped // 2, skipped - 1):    # sentences of the text that went: not on this card
        await core.hub.emit("speech.sentence", {"turn_id": "t1", "offset": offset})
        await settle()
        assert svc.reply.page == shown == len(pages) - 1 and len(core.caption_events()) == n
    await svc.stop()


async def test_sleep_clears_the_reply_as_well(tmp_path):
    core, svc = await make(tmp_path, enabled=True)
    await asked(core)
    await says(core)
    await core.services["overlay"]._cmd_clear({"reason": "lock"}, None)
    await settle()
    assert core.caption_events()[-1] == ("overlay.caption.hide", {"reason": "lock"}) and svc.idle
    assert svc.reply.turn is None
    await svc.stop()


async def test_deleting_the_turn_from_the_chat_takes_its_reply_card_down(tmp_path):
    """chat.deleted names this session's turns: a reply card goes with its own, and no other's."""
    core, svc = await make(tmp_path, enabled=True)
    await asked(core)
    await says(core)
    assert svc.reply.turn == "t1"
    await core.hub.emit("chat.deleted", {"ids": [5], "turns": [{"turn_id": "t9", "user": True, "reply": True}], "token": "a"})
    await settle()
    assert svc.reply.turn == "t1" and core.caption_events()[-1][0] != "overlay.caption.hide"
    await core.hub.emit("chat.deleted", {"ids": [6], "turns": [{"turn_id": "t1", "user": True, "reply": True}], "token": "b"})
    await settle()
    assert svc.reply.turn is None and core.caption_events()[-1][0] == "overlay.caption.hide" and svc.idle
    await svc.stop()


# --------------------------------------------------------------------------- the reply: cost
def pages_sent(core):
    return [(d["reply"], d.get("page")) for t, d in core.caption_events() if t == "overlay.caption" and d.get("reply")]


async def test_a_long_reply_streams_in_and_costs_a_handful_of_updates(tmp_path):
    core, svc = await make(tmp_path)
    await asked(core)
    words = long_reply(1900)
    for i in range(0, len(words), 30):
        await core.hub.emit("chat.delta", {"turn_id": "t1", "text": words[i:i + 30]})
        await asyncio.sleep(0.005)
    await asyncio.sleep(THROTTLE_S + 0.05)
    assert pages_sent(core)[-1][0] == svc.reply.pages[0][0] and pages_sent(core)[-1][1].startswith("1 / ")
    n = len(core.caption_events())
    assert n <= 8                                    # about 1,900 characters, and a handful of updates
    await done(core, words)
    await asyncio.sleep(THROTTLE_S + 0.05)
    assert len(core.caption_events()) <= n + 1       # the page count may settle; nothing else to draw
    await svc.stop()


# --------------------------------------------------------------------------- the reply: paging with the voice
async def paged(tmp_path, monkeypatch, n=1200, spoken=True, **overlay):
    """A long reply that has all arrived, with the card on its first page. No throttle: each step is seen."""
    monkeypatch.setattr(cap, "THROTTLE_S", 0.0)
    core, svc = await make(tmp_path, **{"transcription_seconds": 30, **overlay})
    await asked(core, spoken=spoken)
    if spoken:
        await core.hub.set_state(speaking=True)
    text = long_reply(n)
    await core.hub.emit("chat.delta", {"turn_id": "t1", "text": text})
    await done(core, text)
    return core, svc, svc.reply.pages


async def test_the_card_turns_to_the_page_being_said_one_message_for_each(tmp_path, monkeypatch):
    core, svc, pages = await paged(tmp_path, monkeypatch)
    assert len(pages) >= 4
    assert pages_sent(core) == [(pages[0][0], f"1 / {len(pages)}")]
    for i, (_, start, end) in enumerate(pages[1:], 1):
        await core.hub.emit("speech.sentence", {"turn_id": "t1", "offset": start})
        await settle()
        await core.hub.emit("speech.sentence", {"turn_id": "t1", "offset": start + 3})     # the next sentence, same page
        await settle()
        assert pages_sent(core)[-1] == (pages[i][0], f"{i + 1} / {len(pages)}")
    assert pages_sent(core) == [(t, f"{i + 1} / {len(pages)}") for i, (t, _, _) in enumerate(pages)]   # every page, in order
    assert squash("".join(t for t, _ in pages_sent(core))) == squash(long_reply(1200))        # and nothing cut
    assert len(pages_sent(core)) == len(pages)       # one message for each: none for a sentence inside a page
    await core.hub.set_state(speaking=False)
    await svc.stop()


async def test_the_last_page_stays_its_time_after_the_voice_stops(tmp_path, monkeypatch):
    core, svc, pages = await paged(tmp_path, monkeypatch, transcription_seconds=0.1)
    await core.hub.emit("speech.sentence", {"turn_id": "t1", "offset": pages[-1][1]})
    await settle()
    await asyncio.sleep(0.15)                        # the voice is still on its last sentence: the card stays
    assert svc.place == "desktop" and pages_sent(core)[-1][1] == f"{len(pages)} / {len(pages)}"
    await core.hub.set_state(speaking=False)
    await asyncio.sleep(0.05)
    assert svc.place == "desktop"
    await asyncio.sleep(0.12)
    assert core.caption_events()[-1] == ("overlay.caption.hide", {"reason": "done"}) and svc.idle
    await svc.stop()


async def test_a_sentence_of_another_turn_or_a_wrong_turn_turns_nothing(tmp_path, monkeypatch):
    core, svc, pages = await paged(tmp_path, monkeypatch)
    n = len(core.caption_events())
    await core.hub.emit("speech.sentence", {"turn_id": "other", "offset": pages[2][1]})
    await core.hub.emit("speech.sentence", {"turn_id": None, "offset": pages[2][1]})
    await settle()
    assert len(core.caption_events()) == n and svc.reply.page == 0
    await core.hub.set_state(speaking=False)
    await svc.stop()


async def test_a_short_reply_is_one_page_whatever_the_voice_says(tmp_path, monkeypatch):
    monkeypatch.setattr(cap, "THROTTLE_S", 0.0)
    core, svc = await make(tmp_path, transcription_seconds=30)
    await asked(core)
    await core.hub.set_state(speaking=True)
    await says(core)
    await done(core)
    await core.hub.emit("speech.sentence", {"turn_id": "t1", "offset": 0})
    await settle()
    assert core.caption_events()[-1] == ("overlay.caption", {"text": "what time is it", "state": "final", "reply": REPLY})
    assert not any("page" in d for t, d in core.caption_events())
    assert svc.reply.due() is None
    await core.hub.set_state(speaking=False)
    await svc.stop()


async def test_without_speech_the_card_pages_on_reading_speed(tmp_path, monkeypatch):
    monkeypatch.setattr(cap, "MIN_PAGE_S", 0.04)
    monkeypatch.setattr(cap, "READ_CPS", 1e9)
    core, svc, pages = await paged(tmp_path, monkeypatch, spoken=False, transcription_seconds=0.15)
    await asyncio.sleep(0.04 * len(pages) + 0.1)
    assert pages_sent(core) == [(t, f"{i + 1} / {len(pages)}") for i, (t, _, _) in enumerate(pages)]
    assert svc.place == "desktop"                    # the last page stays its usual time...
    await asyncio.sleep(0.25)
    assert core.caption_events()[-1] == ("overlay.caption.hide", {"reason": "done"}) and svc.idle    # ...then goes
    await svc.stop()


async def test_a_voice_that_never_comes_leaves_the_pages_to_the_clock(tmp_path, monkeypatch):
    """Speech was on but TTS had nothing to speak with: `speaking` never rises."""
    monkeypatch.setattr(cap, "MIN_PAGE_S", 0.04)
    monkeypatch.setattr(cap, "READ_CPS", 1e9)
    monkeypatch.setattr(cap, "THROTTLE_S", 0.0)
    core, svc = await make(tmp_path, transcription_seconds=0.1)
    await asked(core, spoken=True)
    text = long_reply(900)
    await core.hub.emit("chat.delta", {"turn_id": "t1", "text": text})
    await asyncio.sleep(0.1)
    assert len(pages_sent(core)) == 1                # not yet: the voice may still be on its way
    await done(core, text)
    n = len(svc.reply.pages)
    await asyncio.sleep(0.04 * n + 0.1)
    assert [m for _, m in pages_sent(core)] == [f"{i + 1} / {n}" for i in range(n)]
    await asyncio.sleep(0.2)
    assert svc.idle
    await svc.stop()


async def test_the_clock_waits_while_the_voice_speaks(tmp_path, monkeypatch):
    monkeypatch.setattr(cap, "MIN_PAGE_S", 0.02)
    monkeypatch.setattr(cap, "READ_CPS", 1e9)
    core, svc, pages = await paged(tmp_path, monkeypatch)
    await asyncio.sleep(0.2)
    assert len(pages_sent(core)) == 1 and svc._expiry is None            # a long first sentence, and no timer for it
    await core.hub.set_state(speaking=False)
    await svc.stop()


async def test_talking_over_it_stops_the_paging_and_clears_the_card(tmp_path, monkeypatch):
    core, svc, pages = await paged(tmp_path, monkeypatch)
    await core.hub.emit("speech.sentence", {"turn_id": "t1", "offset": pages[1][1]})
    await settle()
    assert pages_sent(core)[-1][1] == f"2 / {len(pages)}"
    n = len(pages_sent(core))
    await core.hub.set_state(listening=True, continuous=True)           # a barge-in
    await settle()
    assert core.caption_events()[-1] == ("overlay.caption", {"text": MARKER, "state": "listening"})
    await core.hub.emit("speech.sentence", {"turn_id": "t1", "offset": pages[2][1]})     # one already on its way
    await core.hub.set_state(speaking=False)
    await asyncio.sleep(0.1)
    assert len(pages_sent(core)) == n and svc.reply.turn is None and svc.reply.due() is None
    await core.hub.set_state(listening=False, continuous=False)
    await svc.stop()


async def test_an_interrupted_turn_stops_the_paging_and_closes_the_card(tmp_path, monkeypatch):
    monkeypatch.setattr(cap, "MIN_PAGE_S", 0.3)
    monkeypatch.setattr(cap, "READ_CPS", 1e9)
    core, svc, pages = await paged(tmp_path, monkeypatch, spoken=False)
    n = len(pages_sent(core))
    await core.hub.emit("chat.done", {"turn_id": "t1", "text": "", "interrupted": True})
    await asyncio.sleep(0.45)                        # past the time the second page was due
    assert len(pages_sent(core)) == n and core.caption_events()[-1][0] == "overlay.caption.hide" and svc.idle
    await svc.stop()


async def test_nothing_runs_between_pages_but_the_one_timer(tmp_path, monkeypatch):
    monkeypatch.setattr(cap, "MIN_PAGE_S", 30.0)
    core, svc, pages = await paged(tmp_path, monkeypatch, spoken=False)
    assert svc._expiry is not None and svc._flush is None and not svc._tasks      # one timer, for the next page
    assert svc._expiry_at == pytest.approx(svc.reply.page_at + 30.0)
    await svc.stop()
    assert svc.idle


async def test_a_streaming_reply_under_a_final_keeps_to_four_a_second(tmp_path):
    """A final doesn't wait, but only a new one: the reply streams while the caption stays final."""
    core, svc = await make(tmp_path)
    await asked(core)
    before = len(core.texts())
    for i in range(10):                              # stays on one page, so every chunk changes the text
        await core.hub.emit("chat.delta", {"turn_id": "t1", "text": f"part {i} of the reply. "})
        await asyncio.sleep(0.07)
    assert len(core.texts()) - before <= 0.7 / THROTTLE_S + 2, replies(core)
    await asyncio.sleep(THROTTLE_S + 0.05)
    assert "part 9" in replies(core)[-1] and "page" not in core.caption_events()[-1][1]   # the newest is never lost to the limit
    await svc.stop()


async def test_in_vr_the_same_image_holds_both(tmp_path):
    core, svc = await make(tmp_path)
    vr = await enter_vr(core, hmd_worn=True)
    await asked(core)
    await settle(10)
    assert vr.shown[-1].size == (render.TRANSCRIPT_W, render.TRANSCRIPT_H)
    await says(core)
    assert vr.shown[-1].size == (render.TRANSCRIPT_W, render.TRANSCRIPT_REPLY_H) and not core.caption_events()
    await svc.stop()


async def test_a_reply_follows_the_owner_out_of_vr(tmp_path):
    core, svc = await make(tmp_path)
    vr = await enter_vr(core, hmd_worn=True)
    await asked(core)
    await says(core)
    vr.connected = False
    await core.hub.set_state(vr={"connected": False})
    await settle(10)
    assert svc.place == "desktop" and vr.hides == 1 and replies(core)[-1] == REPLY
    await svc.stop()


@pytest.mark.parametrize("in_vr", [False, True])
async def test_what_i_said_without_the_reply_shows_no_reply_in_either_place(tmp_path, in_vr):
    core, svc = await make(tmp_path, caption="said", transcription_seconds=30)
    svc.state.min_final_s = 0.0
    vr = await enter_vr(core, hmd_worn=in_vr)
    await asked(core)
    await says(core)
    await settle(10)
    sizes = {i.size for i in vr.shown}
    assert not any(replies(core)) and (render.TRANSCRIPT_W, render.TRANSCRIPT_REPLY_H) not in sizes
    assert svc.reply.turn is None
    await done(core)                                 # the rule with no card: the reply ends it
    await asyncio.sleep(0.03)
    assert svc.place is None and svc.idle
    await svc.stop()


async def test_the_default_shows_the_reply_under_what_was_said(tmp_path):
    core, svc = await make(tmp_path)
    assert core.settings.s.overlay.caption == "said_reply"
    await asked(core)
    await says(core)
    assert replies(core)[-1] == REPLY
    await svc.stop()


async def test_with_the_caption_off_the_reply_does_not_show_alone(tmp_path):
    """The one Caption choice has no reply-only value: off is off."""
    core, svc = await make(tmp_path, caption="off")
    await asked(core)
    await says(core)
    assert core.caption_events() == []
    await svc.stop()


async def test_turning_the_reply_off_takes_it_away_and_lets_what_was_said_go(tmp_path):
    core, svc = await make(tmp_path, transcription_seconds=30)
    svc.state.min_final_s = 0.0
    await asked(core)
    await says(core)
    core.settings.update({"overlay": {"caption": "said"}})
    await asyncio.sleep(0.03)
    assert core.caption_events()[-1][0] == "overlay.caption.hide" and svc.idle
    await svc.stop()


async def test_a_reply_says_the_reply_and_nothing_else(tmp_path):
    core, svc = await make(tmp_path)
    await asked(core)
    await says(core)
    assert set(core.caption_events()[-1][1]) == {"text", "state", "reply"}
    assert not any(t == "notify" for t, _ in core.events)
    await svc.stop()


async def test_the_reply_is_not_logged(tmp_path, caplog):
    core, svc = await make(tmp_path)
    with caplog.at_level("DEBUG", logger="connor.caption"):
        await asked(core)
        await says(core)
    assert "transcription caption: reply, to the desktop" in caplog.text
    assert "what time" not in caplog.text and "ten past" not in caplog.text
    await svc.stop()


# --------------------------------------------------------------------------- beside the cards
WEATHER = {"location": "Springfield", "now": {"temp": 20}}


async def test_a_card_does_not_end_it_and_it_does_not_touch_the_queue(tmp_path):
    core, svc = await make(tmp_path, enabled=True)
    cards = core.services["overlay"]
    await core.hub.card("weather", WEATHER)
    await speak(core)
    await core.hub.card("timer", {"label": "x", "due_ts": 1})          # a new card while it shows
    await settle()
    assert svc.place == "desktop" and not any(t == "overlay.caption.hide" for t, _ in core.caption_events())
    assert cards.queue.current["card"]["kind"] == "weather" and len(cards.queue.waiting) == 1
    await cards._dismiss("done")                     # the cards go; the caption stays
    await settle()
    assert svc.place == "desktop"
    await svc.stop()
    await cards.stop()


async def test_it_does_not_end_a_card(tmp_path):
    core, svc = await make(tmp_path, enabled=True, transcription_seconds=0.02)
    cards = core.services["overlay"]
    await core.hub.card("weather", WEATHER)
    await speak(core)
    await core.hub.set_state(listening=False, continuous=False)
    await core.hub.emit("stt.final", {"text": "hi", "engine": "azure", "ms": 1})
    await asyncio.sleep(0.06)
    assert core.caption_events()[-1][0] == "overlay.caption.hide"
    assert cards.queue.current is not None and not any(t == "overlay.dismiss" for t, _ in core.events)
    await svc.stop()
    await cards.stop()


async def test_sleep_clears_it_with_the_cards(tmp_path):
    core, svc = await make(tmp_path, enabled=True)
    await speak(core)
    await core.services["overlay"]._cmd_clear({"reason": "lock"}, None)
    await settle()
    assert core.caption_events()[-1] == ("overlay.caption.hide", {"reason": "lock"}) and svc.idle
    await svc.stop()


# --------------------------------------------------------------------------- idle
async def test_nothing_runs_while_hidden(tmp_path, monkeypatch):
    drawn = []
    monkeypatch.setattr(render, "transcript", lambda *a: drawn.append(a))
    core, svc = await make(tmp_path)
    await enter_vr(core, hmd_worn=True)
    for i in range(50):                              # status, thinking and the like, all day long
        await core.hub.set_state(thinking=bool(i % 2), hearing=False)
    await core.hub.emit("chat.done", {"turn_id": "t", "text": "x"})
    await settle()
    assert svc.idle and not drawn and not core.caption_events()
    await svc.stop()


async def test_nothing_is_left_after_stop(tmp_path):
    core, svc = await make(tmp_path)
    await speak(core)
    await svc.stop()
    await settle()
    assert svc.idle
    n = len(core.caption_events())
    await core.hub.emit("stt.partial", {"text": "too late"})
    await settle()
    assert len(core.caption_events()) == n


# --------------------------------------------------------------------------- settings
def test_saved_settings_stay_and_the_caption_defaults_to_what_i_said_and_the_reply(tmp_path):
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"overlay": {"enabled": True, "scale": 1.4, "opacity": 0.7,
                                         "position": "top_left", "hidden_kinds": ["qr"]}}), encoding="utf-8")
    s = SettingsStore(p).s.overlay
    assert (s.enabled, s.scale, s.opacity, s.position) == (True, 1.4, 0.7, "top_left")
    assert s.hidden_kinds == ["qr"] and (s.caption, s.transcription_seconds) == ("said_reply", 3.0)


@pytest.mark.parametrize("choice", ["off", "said", "said_reply"])
def test_a_saved_caption_choice_survives_a_load(tmp_path, choice):
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"overlay": {"caption": choice, "transcription_seconds": 40}}), encoding="utf-8")
    s = SettingsStore(p).s.overlay
    assert (s.caption, s.transcription_seconds) == (choice, 40)


# --------------------------------------------------------------------------- what it never reads
def test_no_module_publishes_transcription():
    """Speech for the VRChat chatbox, the interpreter and the rest have their own events."""
    hits = [p for p in (CORE / "modules").rglob("*.py")
            if any(s in p.read_text(encoding="utf-8") for s in ('"stt.partial"', '"stt.final"'))]
    assert hits == []


def test_the_caption_never_logs_or_speaks_what_it_heard():
    src = (CORE / "caption.py").read_text(encoding="utf-8")
    assert "notify" not in src.split('"""', 2)[2] and "log.debug" not in src
    # one line says how far a caption got, so a missing one can be traced: its stage and place, not its words
    infos = [ln for ln in src.splitlines() if "log.info" in ln]
    assert len(infos) == 1 and 'view[1], target)' in infos[0] and "text" not in infos[0].split("#")[0]


def test_only_the_voice_service_publishes_these_events():
    hits = {p.name for p in CORE.rglob("*.py")
            if any(s in p.read_text(encoding="utf-8") for s in ('"stt.partial"', '"stt.final"'))}
    assert hits == {"service.py", "wake_mode.py", "caption.py"}
