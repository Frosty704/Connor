"""Transcription caption: what Connor heard, as a small line on the desktop overlay or in the headset.

It chooses its place by the cards' rule (`DesktopOverlay.vr_active`): the headset while the owner is
in VR, else the desktop. It has one place at a time, and nothing is drawn for the other. Beside
cards, not among them: no card ends it, and it never touches the card queue.

What it reads is only what the voice service already publishes: `stt.partial`, `stt.final` and the
`listening`, `hearing`, `continuous`, `speaking` and `wake` fields of `state`. That is the privacy
boundary. In voice activation these stay silent until the wake word (voice/wake_mode.py), and a
partial that arrives while `wake` says waiting is dropped here as well. Speech for the VRChat
chatbox isn't Connor's transcription: it never reaches these events (modules/vrchat/speech.py).
No engine is assumed: partials show when they come, and a final alone works the same.

Connor's reply goes under it, as one unit with it: the same message on the desktop, the same image
in VR. It reads `chat.user`, `chat.delta`, `chat.done` and `chat.error`, and only for a turn that
answers voice, or one Connor started itself and speaks aloud: `hermes` with `spoken`, and `vr`, a
photo it asks about by itself. Typed chat never shows, and Discord and Persona run no chat turn.
A reply arrives faster than it's spoken and you only hear it once, so a long one is never cut: it
goes into pages that fit the card (whole sentences; one longer than a page is split between words),
and the card shows the page holding what is being said now. The voice says where it is: every
sentence it starts playing publishes `speech.sentence {turn_id, offset}`, `offset` being the
non-blank characters of speech before that sentence (voice/speech.py), so the two splits needn't
agree on sentences. Without speech (speech off, no voice, a failed one) the pages go by reading
speed, READ_CPS, at least MIN_PAGE_S each. More than one page shows an `n / m` marker. The card
stays while Connor speaks, then `transcription_seconds` on the last page; what was said stays with
it. New words from the owner clear both, and an interrupted or failed turn closes them.

Cost: nothing runs while it's hidden, no timer and no render. Text goes out only when it changes,
at most THROTTLE_S apart (a page turn is one update, so one upload in VR); a final doesn't wait.
The desktop gets `overlay.caption {text, state, reply?, page?}` and `overlay.caption.hide
{reason}`. In VR each update is one small PIL image for one overlay, on the path cards take, and
per frame there's only the check for an image kept during a glance at the wrist panel
(connor/vr/runtime.py `cmd_caption`, `_float_held`).

Nothing here is spoken, logged, or kept: it's never a `notify`, and the payload is the text alone.
"""
from __future__ import annotations

import asyncio
import logging
import re
import textwrap
import time
from typing import Any, Callable

from .voice.textproc import strip_markdown

log = logging.getLogger(__name__)

THROTTLE_S = 0.25        # about 4 updates a second
FINAL_WAIT_S = 4.0       # after listening ends: how long a final may still take to arrive
MIN_FINAL_S = 1.0        # a final stays this long however fast the reply starts
MAX_CHARS = 240          # well past two lines, on both the desktop and the headset
MARKER = "Listening"     # no text yet: every engine shows this first
PAGE_COLS = 46           # a line of a reply page, in characters: no more than the headset holds (render.reply_cols;
#                          the desktop's 12 px Verdana holds about 51 lowercase, and its card clamps at 8 lines: capitals
#                          take 1 line more of 5 or 6 at the widest, measured by main.js captionClipChecks)
PAGE_LINES = 6           # lines a reply card holds
PAGED_LINES = 5          # lines of a page when there are several: the sixth row holds the `n / m` marker
READ_CPS = 15.0          # reading speed for paging without speech, characters a second...
MIN_PAGE_S = 3.0         # ...and no page goes by faster than this
REPLY_RAW_MAX = 24000    # streamed text read before giving up until chat.done (a runaway code block)
REPLY_CHUNK = 24         # new characters before the reply is read again, not every delta...
REPLY_BIG = 1500         # ...until it's this long: then a sixteenth of it, so a long reply isn't read over and over
# `source` in chat.user. A voice turn: the three listening modes, the agent's own default, and a
# streaming engine's name (voice/service.py ingest_transcript).
VOICE_SOURCES = frozenset({"ptt", "continuous", "wake", "voice", "azure", "webspeech"})
OWN_SOURCES = frozenset({"hermes", "vr"})      # Connor started it: shown only if it's spoken
EVENTS = frozenset({"stt.partial", "stt.final", "state", "chat.user", "chat.delta", "chat.done", "chat.error",
                    "speech.sentence", "chat.deleted"})

_OPEN_LINK = re.compile(r"!?\[[^\]\n]*(?:\]\([^)\n]*)?$")       # a link still arriving


def tail(text: str, max_chars: int = MAX_CHARS) -> str:
    """The newest part of a long transcript, from a word start where there is one."""
    text = " ".join(str(text or "").split())
    if len(text) <= max_chars:
        return text
    cut = text[-max_chars:]
    space = cut.find(" ")
    return "…" + (cut[space + 1:] if 0 <= space < max_chars // 4 else cut)


_SENTENCE_END = re.compile(r"[.!?…]+[\"')\]]*\s+|\n+")
_WORD = re.compile(r"\S+")


def _lines(text: str, cols: int) -> int:
    """Lines the VR card wraps `text` to (vr/render.py `_wrap`, which the desktop's own wrapping never exceeds)."""
    return sum(len(textwrap.wrap(para, cols) or [""]) for para in text.splitlines() or [""])


def _reply_cols() -> int:
    try:
        from .vr import render
        return min(PAGE_COLS, render.reply_cols())
    except Exception:       # no PIL, no fonts: the budget alone
        return PAGE_COLS


def paginate(text: str, cols: int | None = None) -> list[tuple[str, int, int]]:
    """A reply as pages `(text, start, end)`: whole sentences that fit the card, and a sentence longer
    than a page split between words. `start` and `end` count the non-blank characters before the page
    and through it, which is how the voice says where it is. One page when it all fits in PAGE_LINES;
    otherwise every page holds PAGED_LINES, for the marker."""
    text = text.strip()
    if not text:
        return []
    cols = cols or _reply_cols()
    seen = [0]                                  # non-blank characters before each index
    for ch in text:
        seen.append(seen[-1] + (not ch.isspace()))
    if _lines(text, cols) <= PAGE_LINES:
        return [(text, 0, seen[-1])]
    fits = lambda s, e: _lines(text[s:e].strip(), cols) <= PAGED_LINES
    spans, pos = [], 0
    for m in _SENTENCE_END.finditer(text):
        spans.append((pos, m.end()))
        pos = m.end()
    if pos < len(text):
        spans.append((pos, len(text)))
    pages: list[tuple[int, int]] = []
    cur: tuple[int, int] | None = None          # the page being filled
    for s, e in spans:
        if cur is not None and fits(cur[0], e):
            cur = (cur[0], e)
            continue
        if cur is not None:
            pages.append(cur)
            cur = None
        if fits(s, e):
            cur = (s, e)
            continue
        # one sentence past a page: between words. A word longer than a page is cut where the page is full.
        atoms: list[tuple[int, int]] = []
        for w in _WORD.finditer(text, s, e):
            for a in range(w.start(), w.end(), cols * PAGED_LINES):
                atoms.append((a, min(a + cols * PAGED_LINES, w.end())))
        start, last = atoms[0]
        for a0, a1 in atoms[1:]:
            if fits(start, a1):
                last = a1
            else:
                pages.append((start, last))
                start, last = a0, a1
        cur = (start, e)
    if cur is not None:
        pages.append(cur)
    return [(text[s:e].strip(), seen[s], seen[e]) for s, e in pages if text[s:e].strip()]


def prose(raw: str) -> str:
    """Markdown as speech reads it, keeping its lines. A line with no word in it is dropped, as
    speech drops it, and a link still arriving waits for its end."""
    lines = (" ".join(ln.split()) for ln in strip_markdown(_OPEN_LINK.sub("", raw)).splitlines())
    return "\n".join(ln for ln in lines if re.search(r"\w", ln))


class ReplyState:
    """Connor's reply to one turn, and when it goes. Pure: the caller passes the clock in."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.turn: str | None = None
        self.spoken = True           # the turn is read aloud, so the voice says which page
        self.raw = ""
        self.read_at = 0             # how much of raw `text` has read
        self.pages: list[tuple[str, int, int]] = []     # paginate(): (text, start, end)
        self.page = 0                # the one showing
        self.page_at = 0.0           # since when
        self.at: int | None = None   # where the voice last said it was, in non-blank characters of the shown text
        self.base = 0                # non-blank characters of the turn already wiped (a confirmation): speech counts them
        self.voice_on = False        # the voice is speaking now
        self.timed_at: float | None = None      # since when the pages go by the clock, after the voice
        self.done = False
        self.until: float | None = None

    def open(self, turn: str | None, spoken: bool = True) -> None:
        self.reset()
        self.turn = turn
        self.spoken = spoken

    def wipe(self) -> None:
        """The card goes, the turn doesn't: it's waiting on an answer from the owner."""
        base = self.base + sum(not ch.isspace() for ch in prose(self.raw))
        self.open(self.turn, self.spoken)
        self.base = base             # the voice counts from the start of the turn, not from the wipe

    @property
    def text(self) -> str:
        """The page showing."""
        return self.pages[self.page][0] if self.pages else ""

    @property
    def marker(self) -> str | None:
        """`n / m` while there's more than one page."""
        return f"{self.page + 1} / {len(self.pages)}" if len(self.pages) > 1 else None

    def feed(self, delta: str, now: float = 0.0) -> bool:
        """A streamed delta. -> what shows changed, which happens in chunks, growing with the text."""
        if self.turn is None or self.done or len(self.raw) >= REPLY_RAW_MAX:
            return False
        self.raw += delta
        if len(self.raw) - self.read_at < (REPLY_CHUNK if len(self.raw) <= REPLY_BIG else len(self.raw) // 16):
            return False
        self.read_at = len(self.raw)
        return self._read(self.raw, now)

    def _page_at(self, offset: int) -> int:
        """The page holding the character `offset` non-blank characters in."""
        return max((i for i, (_, start, _) in enumerate(self.pages) if start <= offset), default=0)

    def _read(self, raw: str, now: float) -> bool:
        was = (self.text, self.marker)
        self.pages = paginate(prose(raw))
        if self.at is not None:
            self.page = self._page_at(self.at)
        self.page = min(self.page, max(0, len(self.pages) - 1))
        if not was[0] and self.text:
            self.page_at = now
        return (self.text, self.marker) != was

    def finish(self, text: str, now: float = 0.0) -> None:
        self._read(text or self.raw, now)
        self.done = True

    def speech_at(self, offset: int, now: float) -> bool:
        """The voice began a sentence `offset` non-blank characters into the reply. -> the page turned.
        One before `base` is a sentence of the text a confirmation wiped: nothing here to follow."""
        if offset < self.base:
            return False
        self.at = max(0, offset - self.base)
        page = self._page_at(self.at) if self.pages else 0
        if page == self.page:
            return False
        self.page, self.page_at = page, now
        return True

    def by_clock(self) -> bool:
        """No voice to follow: speech is off, or it's over (or never came) and there's more to read."""
        return not self.spoken or (self.done and not self.voice_on)

    def due(self) -> float | None:
        """When the page turns by itself: reading speed, at least MIN_PAGE_S."""
        if not self.by_clock() or self.page >= len(self.pages) - 1:
            return None
        return self.page_at + max(MIN_PAGE_S, len(self.text) / READ_CPS)

    def tick(self, now: float, hold_s: float) -> bool:
        """-> the page turned."""
        due = self.due()
        if due is None or now < due:
            return False
        self.page, self.page_at = self.page + 1, now
        if self.done and self.page >= len(self.pages) - 1 and self.until is None:
            self.until = now + hold_s            # the last page stays its time
        return True

    def settle(self, speaking: bool, now: float, hold_s: float) -> None:
        """Its time runs once the turn is over, the voice has stopped and the last page is up. A short
        reply's chat.done can come before `speaking` rises, and speech that starts cancels the time.
        Pages not reached yet (the voice stopped short, or never spoke) go by the clock from here."""
        self.voice_on = speaking
        if not self.done:
            return
        if speaking:
            self.until = self.timed_at = None
            return
        if self.spoken and self.timed_at is None:
            self.timed_at, self.page_at = now, now
        if self.until is None and self.page >= len(self.pages) - 1:
            self.until = now + hold_s


class CaptionState:
    """What the caption says now, and when it goes. Pure: the caller passes the clock in."""

    def __init__(self, final_wait_s: float = FINAL_WAIT_S, min_final_s: float = MIN_FINAL_S) -> None:
        self.final_wait_s = final_wait_s
        self.min_final_s = min_final_s
        self.reset()

    def reset(self) -> None:
        self.listening = False
        self.heard = False           # something may have been said: a final can still come
        self.text = ""
        self.final = False
        self.final_at = 0.0
        self.until: float | None = None

    @property
    def view(self) -> tuple[str, str] | None:
        """(text, "listening" | "partial" | "final"), or None while it's hidden."""
        if self.final:
            return self.text, "final"
        if self.text:
            return self.text, "partial"
        if self.listening or self.until is not None:
            return MARKER, "listening"
        return None

    def set_listening(self, on: bool, now: float, press: bool = False) -> None:
        """press: a held talk key or a barge-in, which report no `hearing` of their own."""
        if on == self.listening:
            return
        self.listening = on
        if on:
            self.text, self.final, self.until = "", False, None
            self.heard = press
        elif self.final:
            pass                     # its time is already running
        elif self.text or self.heard:
            self.until = now + self.final_wait_s
        else:
            self.reset()             # nothing was heard: it closes quietly

    def set_hearing(self, on: bool) -> None:
        if on and self.listening:
            self.heard = True

    def partial(self, text: str, now: float) -> None:
        if not text:
            return
        self.text, self.final = text, False
        self.until = None if self.listening else now + self.final_wait_s

    def set_final(self, text: str, now: float, hold_s: float) -> None:
        if not text:
            return
        self.text, self.final, self.final_at = text, True, now
        self.until = now + hold_s

    def reply_started(self, now: float) -> None:
        """A reply that gets no card of its own. With a card, `hold` keeps this away."""
        if self.final and self.until is not None:
            self.until = min(self.until, max(now, self.final_at + self.min_final_s))

    def hold(self) -> None:
        """A reply card is coming or showing: what was said stays with it, however long it takes."""
        if self.final:
            self.until = None

    def release(self, now: float) -> None:
        """No card after all: as for a reply that never had one."""
        if self.final and self.until is None:
            self.until = max(now, self.final_at + self.min_final_s)

    def end(self) -> None:
        listening = self.listening
        self.reset()
        self.listening = listening   # a new request is already open: back to the marker

    def expire(self, now: float) -> None:
        if self.until is not None and now >= self.until:
            self.end()


class TranscriptCaption:
    name = "caption"

    def __init__(self, core, clock: Callable[[], float] = time.monotonic) -> None:
        self.core = core
        self.hub = core.hub
        self._clock = clock
        self.state = CaptionState()
        self.reply = ReplyState()
        self.place: str | None = None        # "desktop", "vr", or None while nothing shows
        # (caption, (reply page, its `n / m` marker or None) or None): up, and confirmed
        self._sent: tuple[tuple[str, str] | None, tuple[str, str | None] | None] | None = None
        self._pending: tuple[tuple[str, str] | None, tuple[str, str | None] | None] | None = None   # in the headset's hands, not yet confirmed
        self._stage = ""
        self._sent_at = float("-inf")
        self._flush: asyncio.TimerHandle | None = None
        self._expiry: asyncio.TimerHandle | None = None
        self._expiry_at: float | None = None
        self._seq = 0                        # VR: only the newest render goes up
        self._tasks: set[asyncio.Task] = set()
        self._listening = self._hearing = self._speaking = False

    @property
    def s(self):
        return self.core.settings.s.overlay

    @property
    def idle(self) -> bool:
        """Nothing shows, and no timer or render is waiting."""
        return self.place is None and self._flush is None and self._expiry is None and not self._tasks

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        self.hub.on_event(self._on_event)
        self.core.settings.on_change(self._on_settings)

    async def stop(self) -> None:
        self.hub.off_event(self._on_event)
        self.core.settings.off_change(self._on_settings)
        self.clear("stop")
        for t in list(self._tasks):
            t.cancel()

    def clear(self, reason: str = "clear") -> None:
        """Sleep, lock or shutdown: gone now, without waiting for its time."""
        self.state.reset()
        self.reply.reset()
        self._close(reason)

    # ------------------------------------------------------------------ where it goes
    def _where(self) -> tuple[str, bool, bool]:
        """(place, caption wanted there, reply wanted there)"""
        overlay = self.core.services.get("overlay")
        caption = self.s.caption
        place = "vr" if overlay is not None and overlay.vr_active() else "desktop"
        return place, caption != "off", caption == "said_reply"

    # ------------------------------------------------------------------ hub hooks
    def _on_event(self, type: str, data: dict) -> None:
        if type not in EVENTS:
            return
        st, reply, now = self.state, self.reply, self._clock()
        if type == "chat.delta":
            if data.get("turn_id") != reply.turn or not reply.feed(str(data.get("text") or ""), now):
                return
        elif type == "speech.sentence":
            if reply.turn is None or data.get("turn_id") != reply.turn \
                    or not reply.speech_at(int(data.get("offset") or 0), now):
                return
        elif type == "state":
            self._on_state(data, now)
        elif type == "stt.partial":
            if self.hub.state.get("wake") == "waiting":
                return                       # before the wake word nothing shows
            self._owner_spoke()
            st.partial(tail(data.get("text")), now)
        elif type == "stt.final":
            self._owner_spoke()
            st.set_final(tail(data.get("text")), now, float(self.s.transcription_seconds))
        elif type == "chat.user":
            self._turn_opened(data)
        elif type == "chat.deleted":
            # the owner deleted this turn from the chat: the reply card goes now, and what was said with it
            hit = [t for t in data.get("turns") or [] if reply.turn is not None and t.get("turn_id") == reply.turn]
            if not hit:
                return
            if hit[0].get("reply"):
                reply.reset()
            if hit[0].get("user") and st.final:
                st.end()
        else:
            self._turn_ended(type, data, now)
        if st.view is not None or reply.text or self.place is not None:
            self._update()

    def _on_state(self, data: dict, now: float) -> None:
        st = self.state
        listening, hearing, speaking = (bool(data.get(k)) for k in ("listening", "hearing", "speaking"))
        if hearing != self._hearing:
            self._hearing = hearing
            st.set_hearing(hearing)
        if listening != self._listening:
            self._listening = listening
            if listening:                    # a wake, a talk press or a barge-in
                self._owner_spoke()
            st.set_listening(listening, now, press=not data.get("continuous"))
            st.set_hearing(hearing)
        if speaking != self._speaking:
            self._speaking = speaking
            if speaking:
                st.reply_started(now)
            self.reply.settle(speaking, now, float(self.s.transcription_seconds))

    def _owner_spoke(self) -> None:
        """New words end the card. A turn waiting on a yes or no goes on after them, though, and
        what it says next is a new card: if they weren't the answer, the turn is cancelled anyway."""
        if self.hub.pending_confirm() is None:
            self.reply.reset()
        else:
            self.reply.wipe()

    def _turn_opened(self, data: dict) -> None:
        source = data.get("source")
        if not (source in VOICE_SOURCES or (source in OWN_SOURCES and data.get("spoken"))):
            return
        if not self._where()[2]:
            return
        if source in OWN_SOURCES and self.state.final:
            self.state.end()                 # this answers nothing the owner has just said
        self.reply.open(data.get("turn_id"), spoken=bool(data.get("spoken")))
        self.reply.voice_on = self._speaking

    def _turn_ended(self, type: str, data: dict, now: float) -> None:
        st, reply = self.state, self.reply
        if reply.turn is None or data.get("turn_id") != reply.turn:
            if type == "chat.done" and not data.get("interrupted"):
                st.reply_started(now)        # with speech off the reply never "speaks"
            return                           # an old turn, cut off by a request already showing
        if type == "chat.error" or data.get("interrupted"):
            reply.reset()                    # errors have their own path
            if st.final:
                st.end()
            return
        reply.finish(str(data.get("text") or ""), now)
        if reply.text:
            reply.settle(self._speaking, now, float(self.s.transcription_seconds))
        else:
            reply.reset()                    # a turn of tools alone has nothing to show
            st.release(now)

    def _on_settings(self, new, changed: set) -> None:
        if "overlay" in changed and self.hub.loop is not None and not self.hub.loop.is_closed():
            self.hub.loop.call_soon_threadsafe(self._update)

    # ------------------------------------------------------------------ showing
    def _update(self) -> None:
        """Bring the screen in line with the state. A timer exists only while it shows."""
        st, reply, now = self.state, self.reply, self._clock()
        place, caption_on, reply_on = self._where()
        if not caption_on:
            st.reset()
        if reply.turn is not None:
            if reply_on:
                st.hold()
            else:
                reply.reset()
                st.release(now)
        view = (st.view, (reply.text, reply.marker) if reply.text else None)
        if view == (None, None):
            was_reply = self._sent is not None and self._sent[0] is None
            self._close("done" if (reply_on if was_reply else caption_on) else "off")
            return
        if self.place is not None and self.place != place:
            self._close(place)               # the owner moved: it follows, and the old place clears
        self._arm_expiry(now)
        if view == self._sent or view == self._pending:
            return
        wait = self._sent_at + THROTTLE_S - now
        if self.place is not None and wait > 0 and not self._urgent(view):
            if self._flush is None:
                self._flush = self.hub.loop.call_later(wait, self._flushed)
            return
        self._send(view, place, now)

    def _urgent(self, view: tuple) -> bool:
        """A new final doesn't wait, and neither does clearing a reply. Everything else does: a
        reply streams under a caption that stays final."""
        caption, reply = view
        old_caption, old_reply = self._sent or (None, None)
        return (caption is not None and caption[1] == "final" and caption != old_caption) \
            or (bool(old_reply) and not reply)

    def _flushed(self) -> None:
        self._flush = None
        self._update()

    def _expired(self) -> None:
        self._expiry, self._expiry_at = None, None
        st, reply, now = self.state, self.reply, self._clock()
        reply.tick(now, float(self.s.transcription_seconds))      # a page by the clock, when there's no voice
        if reply.until is not None and now >= reply.until:
            reply.reset()
            if st.final:
                st.end()                     # they go together
        st.expire(now)
        self._update()

    def _arm_expiry(self, now: float) -> None:
        until = min((t for t in (self.state.until, self.reply.until, self.reply.due()) if t is not None),
                    default=None)
        if until == self._expiry_at:
            return
        self._cancel_expiry()
        if until is not None:
            self._expiry_at = until
            self._expiry = self.hub.loop.call_later(max(0.0, until - now), self._expired)

    def _cancel_expiry(self) -> None:
        if self._expiry is not None:
            self._expiry.cancel()
        self._expiry, self._expiry_at = None, None

    def _cancel_flush(self) -> None:
        if self._flush is not None:
            self._flush.cancel()
        self._flush = None

    def _send(self, shown: tuple, target: str, now: float) -> None:
        self._cancel_flush()
        caption, page = shown
        reply, marker = page or ("", None)
        view = ("", "reply") if reply else caption
        if view[1] != self._stage:
            log.info("transcription caption: %s, to the %s", view[1], target)      # never the text
        self.place, self._sent_at, self._stage = target, now, view[1]
        text, state = caption or ("", "")
        if target == "desktop":
            self._sent = shown
            msg = {"text": text, "state": state}
            if reply:
                msg["reply"] = reply
            if marker:
                msg["page"] = marker
            self.hub.emit_threadsafe("overlay.caption", msg)
            return
        self._seq += 1
        self._pending = shown                # `_sent` only once the headset has it: a refused upload is tried again
        task = asyncio.create_task(self._to_headset(text, state, reply, marker, self._seq, shown), name="caption-render")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _to_headset(self, text: str, state: str, reply: str, marker: str | None, seq: int, shown: tuple) -> None:
        from .vr.render import transcript
        try:
            img = await asyncio.to_thread(transcript, text, state, reply, marker or "")
        except Exception as e:
            log.warning("transcription caption couldn't be drawn: %s", type(e).__name__)
            if seq == self._seq:
                self._pending = None
            return
        if seq != self._seq:
            return                           # a newer stage or a close has taken over
        vr = self.core.services.get("vr")
        if vr is not None and await vr.caption_show_confirmed(img):
            if seq == self._seq:
                self._sent, self._pending = shown, None
            return
        if seq != self._seq:
            return
        # the headset didn't take it (SteamVR refused the upload, or it went away): what it still shows is an
        # older stage, so it goes, and the next stage sends again instead of being taken for a repeat
        self._sent = self._pending = None
        log.warning("transcription caption: the headset didn't take the %s image, the next stage sends again",
                    self._stage)
        if vr is not None:
            vr.caption_hide()

    def _close(self, reason: str) -> None:
        self._cancel_flush()
        self._cancel_expiry()
        place, self.place, self._sent, self._pending, self._stage = self.place, None, None, None, ""
        self._seq += 1
        if place == "desktop":
            self.hub.emit_threadsafe("overlay.caption.hide", {"reason": reason})
        elif place == "vr":
            vr = self.core.services.get("vr")
            if vr is not None:
                vr.caption_hide()


def create(core: Any) -> TranscriptCaption:
    return TranscriptCaption(core)
