"""settings.modules.vrchat"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from ...config import SttEngine, advanced
from ...translate import TRANSLATORS, TranslateEngine  # noqa: F401 - speech.py reads TRANSLATORS from here


class VRChatSettings(BaseModel):
    # Connor's replies in the VRChat chatbox via OSC (VRChat: Action Menu -> Options -> OSC -> Enabled)
    chatbox_enabled: bool = Field(True, description="Show Connor's replies in my VRChat chatbox")
    host: str = advanced("127.0.0.1", group="VRChat", title="OSC host", required=True,
                         description="VRChat listens on 127.0.0.1 unless you changed it.")
    port: int = advanced(9000, group="VRChat", title="OSC port", ge=1, le=65535,
                         description="VRChat listens on 9000 unless you changed it.")
    show_typing: bool = True               # typing indicator while Connor thinks/generates
    include_user: bool = False             # show "Q: <your question>" while Connor thinks
    prefix: str = ""                       # put in front of every reply message
    # VRChat's own limits are fixed (chatbox.py): 5 messages in 5 s and at least 1.5 s apart, 144 characters
    # a message, and no chatbox notification sound
    # how long each window stays before scrolling
    scroll_hold_s: float = advanced(3.0, group="VRChat", title="Scroll every", ge=1.0, le=30.0,
                                    description="Seconds. Long replies scroll word by word in windows of 144 characters.")
    clear_after_s: float = Field(default=0.0, ge=0.0, le=600.0)   # 0 = leave the last message up
    # live translation (the live_translation module's `interpreter.subtitle` events): each FINAL
    # translated line goes to the chatbox (queued, oldest dropped when more than a few behind),
    # tagged "[EN] " with the target language
    chatbox_translations: bool = True
    # speech to the chatbox (speech.py): the user's own words, on their own bind, without Connor.
    # hold: while held | toggle: press, speak, press, one message | continuous: each pause sends a
    # message until pressed again or 120 s of quiet | voice: always listening on a local
    # engine (either Parakeet if chosen below, otherwise Whisper), only what follows speech_wake_word goes out.
    # What ends a message is the Voice tab's Silence to end (stt.endpoint_silence_ms), and the start,
    # stop and failure sounds follow its Sounds switch (general.sound_effects).
    # speech_language is also the language translate_engine translates from.
    speech_enabled: bool = False
    speech_hotkey: str = ""                # a global hotkey, "" = none (the VR action works either way)
    speech_mode: Literal["hold", "toggle", "continuous", "voice"] = "hold"
    speech_engine: SttEngine = "whisper"
    speech_language: str = "en"
    speech_wake_word: str = "chatbox"      # voice
    # translate_engine also recognizes: gemma, translategemma and whisper_claude use Whisper (Parakeet
    # if it's chosen above and the source is English), azure hears and translates
    translate_enabled: bool = False
    translate_engine: TranslateEngine = "gemma"
    translate_to: str = "ja"
