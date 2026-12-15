"""User settings: one pydantic model, persisted to data/settings.json.

Every workstream reads its own section. Change listeners are notified with the
set of top-level section names that changed so services can hot-reload.
"""
from __future__ import annotations

import json
import logging
import threading
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, ValidationInfo, field_validator, model_validator

from . import paths, theme
from .providers import legacy_provider

log = logging.getLogger(__name__)

MAX_SURFACE_NOTE = 300


def advanced(default: Any = ..., *, group: str, title: str, description: str = "", **kw) -> Any:
    """A tuning knob: shown in the Advanced tab, not with its feature. The key stays the same, so
    no saved value moves. Never for a safety, permission, privacy or confirmation setting (one
    exception, at the owner's explicit request: modules.discord.persona_safety).

    labels: names for a Literal's values. options: a fixed list for a plain string field.
    ui_min / ui_max: limits the control applies; unlike ge / le a saved value outside them still
    loads, and on a core section that matters, because one bad value there fails the whole file.
    required: the control refuses an empty value."""
    extra: dict[str, Any] = {"advanced": True, "group": group}
    for k in ("labels", "options", "ui_min", "ui_max", "required"):
        if k in kw:
            extra[k] = kw.pop(k)
    return Field(default, title=title, description=description, json_schema_extra=extra, **kw)


class General(BaseModel):
    assistant_name: str = "Connor"
    user_name: str = ""
    persona: str = (
        "Dry, warm, concise. Talks like a capable friend, not a corporate bot. "
        "Answers in one or two spoken sentences unless asked for more."
    )
    location: str = ""            # free text, e.g. "Seattle, WA" (weather, local time)
    units: Literal["metric", "imperial"] = "imperial"
    currency: str = "USD"
    sound_effects: bool = True
    # Connor saves lasting facts without being asked (the remember tool, in the turn) and reviews a quiet chat
    # with the Fast model for ones it missed (agent/memory_review.py). Off: only what the user asks for.
    remember_on_its_own: bool = True

    @property
    def timezone(self) -> str:
        """Not a setting any more: always this PC's zone (\"\" = the system's). Kept as a constant for the
        readers in files other work owns (agent/service.py, discord/persona/service.py): delete it with them."""
        return ""


# Which turns use the Smart model. The old pair of switches (captures, PC-control tasks) as one choice.
RouteToSmart = Literal["never", "captures", "captures_and_pc"]
MAX_TOKENS = 8192            # per reply, including thinking; the agent raises it to 16000 at xhigh and max effort


class LLM(BaseModel):
    # A model is a provider (connor/providers.py) plus that provider's model id. A provider id this
    # version doesn't know falls back to Anthropic at use, so a bad value can't fail the whole file.
    fast_provider: str = "anthropic"
    fast_model: str = "claude-haiku-5-5"
    smart_provider: str = "anthropic"
    smart_model: str = "claude-sonnet-5-5"
    # provider id -> address, for the providers whose address can change (local servers)
    base_urls: dict[str, str] = Field(default_factory=dict)
    route_to_smart: RouteToSmart = advanced(
        "captures", group="Language model", title="Smart model for",
        description="Which turns use the Smart model, when both models are on the same provider. "
                    "With Fast and Smart the same model it only changes which effort is used.",
        labels={"never": "Nothing: always Fast", "captures": "Captures and screenshots",
                "captures_and_pc": "Captures, screenshots and PC-control tasks"})
    # Reasoning effort (output_config.effort). "default" = the model's own default
    # (Haiku 5.5: medium, Sonnet 5.5: high). Thinking tokens count toward max_tokens.
    fast_effort: Literal["default", "low", "medium", "high", "xhigh", "max"] = "default"
    smart_effort: Literal["default", "low", "medium", "high", "xhigh", "max"] = "default"
    # the server-side web_search tool ($10 per 1000 searches on Anthropic) and web_fetch, as one switch
    web: bool = True
    web_search_max_uses: int = advanced(2, group="Language model", title="Searches per question",
                                        description="Web searches the model may run for one question. Each one costs money.",
                                        ui_min=1, ui_max=20)
    max_history_turns: int = advanced(16, group="Language model", title="Recent turns kept",
                                      description="Earlier turns of the conversation sent with each message.",
                                      ui_min=0, ui_max=200)

    # Not settings any more. The agent (agent/service.py, in files other work owns) reads these names:
    # read-only, derived from the settings above or fixed. Delete them once it reads the values itself.
    @property
    def route_vision_to_smart(self) -> bool:
        return self.route_to_smart != "never"

    @property
    def route_pc_tasks_to_smart(self) -> bool:
        return self.route_to_smart == "captures_and_pc"

    @property
    def web_search(self) -> bool:
        return self.web

    @property
    def web_fetch(self) -> bool:
        return self.web

    @property
    def max_tokens(self) -> int:
        return MAX_TOKENS

    @property
    def tool_search(self) -> bool:
        """Always on: tool definitions load on demand instead of every turn, where the provider can
        (providers.py says which), and through Connor's own search where it can't."""
        return True


SttEngine = Literal["whisper", "azure", "webspeech", "parakeet", "parakeet_gpu"]   # also the renderer's stt_engines.js
LOCAL_ENGINES = ("whisper", "parakeet", "parakeet_gpu")  # decode on this PC, from audio Silero cut


class STT(BaseModel):
    # webspeech = the Web Speech API of a hidden helper browser (Chrome for Testing in
    # tools\chrome-for-testing, see voice/stt_webspeech.py); audio goes to the browser vendor's cloud
    # parakeet = local on the CPU, English only, an optional model (voice/stt_parakeet.py). Whisper is
    # used while it isn't installed, or when `language` isn't English
    # parakeet_gpu = the same model on the GPU, in a separate process, for when the CPU is what's scarce
    # (voice/stt_parakeet_gpu.py). Optional and installed on its own. If it can't run: parakeet, then Whisper
    engine: SttEngine = "whisper"
    # Whisper loads int8_float16 on the GPU and int8 on the CPU (voice/tuning.py); the GPU choice falls back
    # to the CPU by itself when CUDA can't load (voice/stt_whisper.py)
    whisper_model: str = advanced(
        "large-v3-turbo", group="Speech recognition", title="Whisper model",
        description="Used by the Whisper engine, live translation and the chatbox when they run on Whisper. "
                    "A smaller model runs on a weaker GPU or a CPU and is less accurate.",
        options=["tiny", "base", "small", "medium", "large-v2", "large-v3", "large-v3-turbo", "distil-large-v3"])
    whisper_device: Literal["cuda", "cpu"] = advanced(
        "cuda", group="Speech recognition", title="Whisper device",
        description="Also used by live translation and the chatbox when they run on Whisper. "
                    "CUDA falls back to the CPU, slowly, when the GPU can't load it.",
        labels={"cuda": "CUDA (GPU)", "cpu": "CPU"})
    # words on the screen while you talk, on parakeet_gpu only (voice/live_preview.py). Off by default: it's
    # extra GPU work while you talk, and its cost next to VR isn't measured
    parakeet_gpu_preview: bool = False
    language: str = "en"                   # whisper language code, "" = auto-detect
    azure_language: str = "en-US"          # the locale of both cloud engines, Azure and the browser's
    # Azure Speech (STT + live translation) profanity handling; Whisper is unaffected
    profanity: Literal["masked", "removed", "raw"] = "masked"
    input_device: str | None = None        # sounddevice device name, None = default
    # continuous and wake modes (they build the same listener): utterances end automatically
    # after this much silence; the VRChat chatbox's Speech to chatbox uses it too
    endpoint_silence_ms: int = advanced(700, group="Listening", title="Silence to end",
                                        description="Milliseconds of quiet that end a request, in continuous and voice-activated modes, "
                                                    "and a message to the VRChat chatbox.",
                                        ui_min=200, ui_max=5000)
    barge_in: bool = True                  # talking over Connor stops its speech (continuous, wake)
    barge_in_sensitivity: float = advanced(
        0.5, group="Listening", title="Barge-in sensitivity",
        description="How easily you interrupt Connor by talking over it. Higher interrupts more easily, with more risk "
                    "of its own voice cutting itself off.", ui_min=0.0, ui_max=1.0)
    # "Listen to" device shared by the song_id and live_translation modules (generic capture in voice/listen.py):
    # "loopback:<playback device>" (what plays on it) or "input:<recording device>";
    # a bare name matches playback devices first. None = Automatic (the default output,
    # or whichever playback device currently carries audio).
    listen_device: str | None = None
    # dictionary: names/words recognition is biased toward (Azure phrase list, Whisper hotwords,
    # near-miss spelling correction). custom_words_auto adds your name, the assistant's name,
    # names the running modules contribute (e.g. contacts) and (recognizer biasing only, max 50) the apps you
    # open most / Steam games played recently.
    custom_words: list[str] = Field(default_factory=list)
    custom_words_auto: bool = True
    # voice-activated mode (hotkeys.talk_mode = "wake"): always listening on a LOCAL engine,
    # Connor only receives what follows the wake word. "" = the assistant's name.
    wake_word: str = ""
    # who recognizes the request after the wake word: the same local engine, or Azure
    # (only the post-wake audio is sent; costs Azure time per activation, needs a key)
    wake_prompt_engine: Literal["same", "azure"] = "same"
    # what hears the wake word. transcription: every speech segment goes through the speech engine.
    # microwakeword: a small local model fires the wake by itself and nothing is transcribed before it
    # does (voice/wake_detector.py). It knows one name; for any other, transcription with a notice
    wake_detector: Literal["transcription", "microwakeword"] = "transcription"
    # figures from data/research/wakeword.md, section 3
    wake_cutoff: float = advanced(0.9, group="Listening", title="microWakeWord cutoff",
                                  description="How sure the detector must be before it wakes. Lower catches more and "
                                              "false-wakes much more. Expected, for a bare \"Connor\" (mostly synthetic "
                                              "voices): 0.97 catches 31 % with 2 false wakes an hour, 0.9 catches 60 % "
                                              "with 5, 0.8 catches 76 % with 10, 0.7 catches 84 % with 15, 0.5 catches "
                                              "92 % with 26.",
                                  ui_min=0.5, ui_max=0.99)


class TTS(BaseModel):
    enabled: bool = True
    # azure, elevenlabs: cloud, need a key. kokoro: free, on this PC, installed from the Voice tab. sapi: the
    # Windows voices, always there. pocket (CPU) and gptsovits (NVIDIA GPU): free character voices on this PC, an
    # engine installed from the Voice tab plus a voice package imported there (voice/voicepack.py). Whichever is
    # chosen, a failing or unavailable one falls back to the next that can speak (voice/speech.py FALLBACKS), so
    # there is always a voice.
    provider: Literal["azure", "elevenlabs", "kokoro", "sapi", "pocket", "gptsovits"] = "azure"
    pocket_voice: str = ""                 # an imported voice's id, or "builtin:alba"; "" = the built-in one
    gptsovits_voice: str = ""              # an imported voice's id; "" = none chosen, so it can't speak
    gptsovits_dir: str = ""                # an existing GPT-SoVITS install to use instead of Connor's own; "" = Connor's own
    gptsovits_in_vr: bool = True           # false: while SteamVR is connected the Pocket voice (or the next free one) speaks
    kokoro_voice: str = "af_heart"
    sapi_voice: str = ""                   # a Windows voice id from the Voice tab; "" = the Windows default
    azure_voice: str = "en-US-AndrewMultilingualNeural"
    azure_style: str = ""                  # e.g. "cheerful", "" = default
    rate: str = "+0%"
    pitch: str = advanced("+0%", group="Speech output", title="Pitch",
                          description="Azure voice pitch as a percentage, for example +5% or -10%. A voice profile can set its own.")
    elevenlabs_voice_id: str = ""
    elevenlabs_voice_name: str = ""        # display name of the chosen voice (UI only)
    elevenlabs_model: str = advanced(
        "eleven_flash_v2_5", group="Speech output", title="ElevenLabs model",
        description="Flash is the fastest and cheapest per character; Multilingual and v3 sound better.",
        options=["eleven_flash_v2_5", "eleven_turbo_v2_5", "eleven_multilingual_v2", "eleven_v3"])
    # replies longer than this many characters are spoken by Azure to save ElevenLabs quota; 0 = ElevenLabs
    # speaks every reply. When ElevenLabs fails, Azure always takes over (never silence).
    elevenlabs_max_chars: int = 0
    output_device: str | None = None
    volume: float = 1.0
    thinking_sound: bool = True            # soft loop while Connor is processing
    thinking_sound_delay_ms: int = advanced(
        900, group="Speech output", title="Thinking sound delay",
        description="Milliseconds of waiting after you stop talking before the thinking sound starts.",
        ui_min=0, ui_max=5000)


    @field_validator("elevenlabs_max_chars", mode="before")
    @classmethod
    def _max_chars(cls, v: Any) -> int:
        """Core section: a bad value is pulled back (0 = every reply), never a reason to refuse the file."""
        try:
            return max(0, min(100_000, int(v)))
        except (TypeError, ValueError, OverflowError):
            return 0


class Hotkeys(BaseModel):
    talk: str = "ctrl+shift+space"
    # hold: push-to-talk | toggle: press to start, press to stop |
    # continuous: press once; Connor listens until you stop talking, answers, and stops
    # listening. You can talk over its reply. (Local VAD gates the mic: nothing is sent to
    # Azure until speech is detected; no speech within 8 s -> off.)
    # wake: voice activated - always listening on this PC, activated by the wake word
    # (stt.wake_word); the talk key then just activates without saying it
    talk_mode: Literal["hold", "toggle", "continuous", "wake"] = "hold"
    stop_speaking: str = "ctrl+shift+backspace"
    desktop_capture: str = "ctrl+shift+f12"


# The reach of each placement setting on VR, (lowest, highest) in the field's own unit. The VR tab's
# sliders (app/renderer/tabs/vr.js VR_PLACE) cover exactly these: a test compares them.
VR_PLACEMENT: dict[str, tuple[float, float]] = {
    "caption_height_m": (-0.20, 0.60), "caption_distance_m": (0.4, 2.0), "caption_size_pct": (50.0, 200.0),
    "popup_height_m": (-0.60, 0.40), "popup_distance_m": (0.4, 2.0), "popup_size_pct": (50.0, 200.0),
}


class VR(BaseModel):
    enabled: bool = True
    panel_mode: Literal["wrist", "follow", "world"] = "wrist"
    panel_hand: Literal["left", "right"] = "left"
    panel_width_m: float = 0.32
    panel_visible: bool = True
    gesture_capture: bool = True           # L-shape hand frame via skeletal input
    gesture_hold_ms: int = advanced(900, group="VR", title="Hold steady for",
                                    description="Milliseconds to hold the hand frame steady before it takes the photo. 0: only the trigger does.",
                                    ui_min=0, ui_max=3000)
    capture_default_prompt: str = advanced("What am I looking at?", group="VR", title="Default prompt",
                                           description="What Connor is asked right after a hand-frame photo, when Ask Connor right away is on.")
    capture_auto_ask: bool = False         # True = ask Connor the default prompt right after the shutter
    # A hand-frame photo rides along with the next utterance for 120 s (vr/pending.py CAPTURE_PENDING_S) and
    # is the rectangle spanned by the hands (FRAME_ASPECT in vr/runtime.py): neither is a setting any more.
    frame_inset: float = advanced(0.12, group="VR", title="Hand deadzone",
                                  description="How far the photo shrinks inward on each side, as a fraction, so your hands stay out of it.",
                                  ui_min=0.0, ui_max=0.3)
    launch_with_steamvr: bool = False      # user must opt in explicitly
    # wrist panel placement relative to the controller (left-hand values; mirrored for the right hand)
    wrist_width_m: float = 0.22
    wrist_x_cm: float = 0.0
    wrist_y_cm: float = 6.0
    wrist_z_cm: float = 8.0
    wrist_pitch_deg: float = -50.0
    wrist_yaw_deg: float = 0.0
    wrist_roll_deg: float = 0.0
    wrist_fade: bool = True                # fade the wrist panel when you are not looking at it
    wrist_fade_min: float = advanced(0.1, group="VR", title="Faded to",
                                     description="How visible the wrist panel stays when you look away, from 0 (invisible) to 0.5.",
                                     ui_min=0.0, ui_max=0.5)
    # answer pop-ups: rich cards (price, weather, song, images...) float in front of you briefly
    popup_cards: bool = True
    # how long a card stays, in the headset and on the desktop overlay: one control, shown in both tabs
    # (Overlay.seconds is gone). Images, songs and captures stay 1.5x as long.
    popup_seconds: float = 8.0
    # Where the subtitles (the transcription caption and the reply card under it, connor.caption) and the
    # answer cards (connor.popup) float in the headset: the VR tab, in plain view, with a preview. The
    # defaults are where they have always been, so nothing moves until someone drags a slider. Heights are
    # metres above the eye line (a card's is its centre, negative = below; the subtitles' is their top edge,
    # which stays put whatever they show), distances metres in front, sizes a percent of the usual width.
    # An out-of-range or unreadable saved value is pulled back into VR_PLACEMENT, never a reason to refuse the file.
    caption_height_m: float = 0.25
    caption_distance_m: float = 0.85
    caption_size_pct: float = 100.0
    popup_height_m: float = -0.18
    popup_distance_m: float = 0.8
    popup_size_pct: float = 100.0

    @field_validator(*VR_PLACEMENT, mode="before")
    @classmethod
    def _placement(cls, v: Any, info: ValidationInfo) -> float:
        name = str(info.field_name)
        lo, hi = VR_PLACEMENT[name]
        try:
            x = float(v)
        except (TypeError, ValueError, OverflowError):
            x = float("nan")
        return min(hi, max(lo, x)) if x == x else float(cls.model_fields[name].default)


class Overlay(BaseModel):
    """Desktop overlay (connor/overlay.py): cards drop down from the top of the screen.
    Off until the owner turns it on."""
    enabled: bool = False
    position: Literal["top_center", "top_left", "top_right"] = "top_center"
    monitor: str = ""                      # Electron display id, "" = the primary monitor
    scale: float = Field(default=1.0, ge=0.6, le=2.0)
    opacity: float = advanced(1.0, group="Overlay", title="Opacity",
                              description="How solid the overlay is, from 0.3 to 1.", ge=0.3, le=1.0, ui_min=0.3, ui_max=1.0)
    hidden_kinds: list[str] = Field(default_factory=list)  # card kinds that never show (new kinds show)
    # How long a card stays is vr.popup_seconds. SteamVR running with the headset off always counts as
    # desktop, so cards still show on the monitor.
    # The transcription caption (connor/caption.py), apart from the cards' switches, on the desktop and in
    # the headset alike: off | said (what Connor heard) | said_reply (and its reply under it)
    caption: Literal["off", "said", "said_reply"] = "said_reply"
    transcription_seconds: float = advanced(3.0, group="Overlay", title="Transcription stays for",
                                            description="Seconds what Connor heard stays after you finish, "
                                                        "and its reply after it stops speaking.",
                                            ui_min=1, ui_max=15)


class PersonaSurface(BaseModel):
    """Which persona profile one place speaks with, and how much of it is sent (connor/personas).
    The same options on every surface; each surface only sets its own defaults."""
    profile: str = "connor"                # profile id: "connor", "me" or a profile under data/persona/profiles
    detail: Literal["card", "full"] = "card"       # the short voice card or the whole master
    examples: int = Field(0, ge=0, le=11)          # lines retrieved per message (uncached)
    anchors: int = Field(0, ge=0, le=3)            # random style lines per message (uncached)
    strength: Literal["light", "full"] = "full"
    name_mode: Literal["keep", "adopt"] = "keep"   # adopt: says the profile's name; wake word and labels don't change
    note: str = ""                         # one short standing note, cached with the voice

    @field_validator("note")
    @classmethod
    def _short_note(cls, v: str) -> str:
        return " ".join(str(v or "").split())[:MAX_SURFACE_NOTE].rstrip()


class Persona(BaseModel):
    """settings.persona. The Discord surface is settings.modules.discord.surface."""
    # a character on Connor says its own name. Connor's own profile is unaffected: the same name.
    connor: PersonaSurface = Field(default_factory=lambda: PersonaSurface(name_mode="adopt"))
    # How much of a voice is sent to a friend's or a group's conversation: profile id -> "card" (the short
    # version, no example lines) or "full" (the whole text with its additions, plus example lines). A voice
    # with no entry gets the usual rule in connor/personas/voice.py. This was each friend's and each group's
    # `detail`; the migration step "voices_detail" moved it here. Advanced > Voices. The Connor and Discord
    # surfaces never read it: they send what their own `detail`, `examples` and `anchors` say.
    voice_send: dict[str, Literal["card", "full"]] = Field(default_factory=dict)
    auto_compile: bool = advanced(
        True, group="Voices", title="Update a voice's short version by itself",
        description="After you edit a voice's text, its short version is made again a few seconds after you stop typing. "
                    "Each one is one call to the Fast model, priced by the size of the text: the voice's page in the Voices "
                    "tab says what it costs for that voice, and a short text needs no call. Off: use Update in the voice's Details.")

    @field_validator("voice_send", mode="before")
    @classmethod
    def _known_sends(cls, v: Any) -> dict:
        """One bad entry mustn't fail this core section, so only the ones that read are kept."""
        return {str(k): s for k, s in v.items() if s in ("card", "full")} if isinstance(v, dict) else {}


class PC(BaseModel):
    allow_shell: bool = True               # the "Off" of the General tab's PC commands row; how it asks: confirm.pc_commands


class Tools(BaseModel):
    image_provider: Literal["ddg", "brave", "wikimedia"] = advanced(
        "ddg", group="Search tools", title="Image search",
        description="Where image searches come from. Brave needs a key (Keys tab).",
        labels={"ddg": "DuckDuckGo", "brave": "Brave (needs key)", "wikimedia": "Wikimedia Commons"})
    safe_search: bool = True


# --------------------------------------------------------------------------- colors
class Theme(BaseModel):
    """settings.ui.theme: a preset and the owner's own colors (connor/theme.py). Shown in the General
    tab's Colors box. Bad values are pulled back to the default, not refused: this section is core,
    and one bad value in it would otherwise send the whole file to .bad.json."""
    preset: str = theme.DEFAULT_PRESET
    overrides: dict[str, str] = Field(default_factory=dict)   # element -> "#rrggbb"

    @model_validator(mode="before")
    @classmethod
    def _shape(cls, data: Any) -> Any:
        return data if isinstance(data, (dict, BaseModel)) else {}

    @field_validator("preset", mode="before")
    @classmethod
    def _preset(cls, v: Any) -> str:
        return theme.clean_preset(v)

    @field_validator("overrides", mode="before")
    @classmethod
    def _overrides(cls, v: Any) -> dict[str, str]:
        return theme.clean_overrides(v)


class UI(BaseModel):
    theme: Theme = Field(default_factory=Theme)

    @model_validator(mode="before")
    @classmethod
    def _shape(cls, data: Any) -> Any:
        return data if isinstance(data, (dict, BaseModel)) else {}


# --------------------------------------------------------------------------- confirmations
# settings.confirm: how each group of yes/no confirmations asks (connor/confirm_policy.py maps
# every confirmation kind to one of these groups). Permission settings: shown in the General tab's
# Confirmations box, never in Advanced. Out-of-range or unknown values are pulled back in, not
# rejected: one bad value in a core section would otherwise send the whole file to .bad.json.
# Only the actions of the core and of the Discord module are decided here. An MCP server's own
# Confirm, and the Permissions select of Hermes and the coding agent, decide for theirs.
CONFIRM_MODES = ("ask", "soft", "never")
CONFIRM_SOFT_MIN_S, CONFIRM_SOFT_MAX_S, CONFIRM_SOFT_DEFAULT_S = 2.0, 120.0, 5.0
CONFIRM_ASK_MIN_S, CONFIRM_ASK_MAX_S, CONFIRM_ASK_DEFAULT_S = 15.0, 600.0, 90.0


def _clamp_seconds(v: Any, lo: float, hi: float, default: float) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    if f != f:                                   # NaN
        return default
    return max(lo, min(hi, f))


class ConfirmGroup(BaseModel):
    """"ask": nothing happens until the user says yes; it gives up after the Ask wait.
    "soft" (Go ahead unless I say no): it goes ahead by itself after Confirm.soft_s seconds unless
    the user says no. "never" (Don't ask): it just runs; the log still records that it did."""
    mode: Literal["ask", "soft", "never"] = "ask"

    @field_validator("mode", mode="before")
    @classmethod
    def _mode(cls, v: Any) -> Any:
        return v if v in CONFIRM_MODES else "ask"


def _group(mode: str = "ask") -> Any:
    return Field(default_factory=lambda: ConfirmGroup(mode=mode))


class Confirm(BaseModel):
    """Two rows in the General tab: PC commands (shell, closing apps; `pc.allow_shell` is its Off)
    and Discord sends (messages, images, starting the background client;
    `modules.discord.send_enabled` is its Off). One wait for Go ahead (soft_s) and one for Ask
    (ask_timeout_s), shared by every kind that asks, including Hermes's and the coding agent's
    permission requests and a Discord reply held for its safety.
    A new install asks before PC commands and doesn't ask before Discord sends."""
    ask_timeout_s: float = CONFIRM_ASK_DEFAULT_S      # how long an Ask waits (callers with their own wait keep it)
    soft_s: float = CONFIRM_SOFT_DEFAULT_S            # how long a Go ahead unless I say no waits
    pc_commands: ConfirmGroup = _group("ask")
    discord_sends: ConfirmGroup = _group("never")

    @field_validator("ask_timeout_s", mode="before")
    @classmethod
    def _ask(cls, v: Any) -> float:
        return _clamp_seconds(v, CONFIRM_ASK_MIN_S, CONFIRM_ASK_MAX_S, CONFIRM_ASK_DEFAULT_S)

    @field_validator("soft_s", mode="before")
    @classmethod
    def _soft(cls, v: Any) -> float:
        return _clamp_seconds(v, CONFIRM_SOFT_MIN_S, CONFIRM_SOFT_MAX_S, CONFIRM_SOFT_DEFAULT_S)


# --------------------------------------------------------------------------- modules
# Optional features ("modules", connor/modules) keep their settings in `settings.modules.<id>`,
# validated by each module's own pydantic model. The models are registered here by the module
# manager at discovery (config never imports a module package itself); a section whose module
# is not installed any more is kept verbatim (as a plain dict) so nothing is lost.
MODULE_MODELS: dict[str, type[BaseModel]] = {}
_models_loaded = False


def register_module_settings(module_id: str, model: type[BaseModel] | None) -> None:
    if model is None:
        MODULE_MODELS.pop(module_id, None)
    else:
        MODULE_MODELS[module_id] = model


def _ensure_module_models() -> None:
    """Make sure the installed modules' settings models are registered (lazy: the manager's
    discovery only imports each module's small `module.py` spec, never its services)."""
    global _models_loaded
    if _models_loaded:
        return
    _models_loaded = True
    try:
        from . import modules
        modules.register_settings_models()
    except Exception:
        log.exception("module discovery for settings failed")


def _lenient_validate(model: type[BaseModel], value: Any) -> BaseModel:
    """Validate a stored module section; drop only the fields that are invalid."""
    data = dict(value) if isinstance(value, dict) else {}
    for _ in range(len(data) + 1):
        try:
            return model.model_validate(data)
        except ValidationError as e:
            bad = {err["loc"][0] for err in e.errors() if err.get("loc")}
            bad &= set(data)
            if not bad:
                break
            log.warning("settings: dropping invalid %s fields %s", model.__name__, sorted(bad))
            for k in bad:
                data.pop(k, None)
    return model()


class ModulesSettings(BaseModel):
    """`settings.modules`: which modules are on, plus one section per module (`modules.<id>`)."""
    model_config = ConfigDict(extra="allow")

    # module id -> on/off. A module missing here uses its default_enabled.
    enabled: dict[str, bool] = Field(default_factory=dict)
    # one-time settings migrations already applied (connor/modules/migrate.py)
    migrated: list[str] = Field(default_factory=list, json_schema_extra={"hidden": True})

    @model_validator(mode="before")
    @classmethod
    def _sections(cls, data: Any, info: ValidationInfo) -> Any:
        _ensure_module_models()
        if isinstance(data, BaseModel):
            data = data.model_dump()
        data = dict(data or {})
        lenient = bool((info.context or {}).get("lenient")) if info is not None else False
        for mid, model in MODULE_MODELS.items():
            if mid in ("enabled", "migrated"):
                continue
            v = data.get(mid)
            if isinstance(v, model):
                continue
            data[mid] = _lenient_validate(model, v) if lenient else model.model_validate(v or {})
        return data

    def section(self, module_id: str) -> Any:
        """The module's settings object (its pydantic model), or None."""
        return (self.__pydantic_extra__ or {}).get(module_id)


class Settings(BaseModel):
    general: General = Field(default_factory=General)
    persona: Persona = Field(default_factory=Persona)
    llm: LLM = Field(default_factory=LLM)
    stt: STT = Field(default_factory=STT)
    tts: TTS = Field(default_factory=TTS)
    hotkeys: Hotkeys = Field(default_factory=Hotkeys)
    vr: VR = Field(default_factory=VR)
    overlay: Overlay = Field(default_factory=Overlay)
    pc: PC = Field(default_factory=PC)
    tools: Tools = Field(default_factory=Tools)
    confirm: Confirm = Field(default_factory=Confirm)
    ui: UI = Field(default_factory=UI)
    modules: ModulesSettings = Field(default_factory=ModulesSettings)


def _migrate_raw(raw: dict) -> None:
    """In-place fixes of an older settings.json before it's merged onto the defaults."""
    d = raw.get("discord") if isinstance(raw, dict) else None
    if isinstance(d, dict) and "bridge_send_cap_v" not in d:
        # every save dumps all fields, so the old default cap (30/h, which silently blocked
        # persona sends) is in everyone's file; reset it to the new default (0 = unlimited)
        if d.get("bridge_max_sends_per_hour") == 30:
            d["bridge_max_sends_per_hour"] = 0
        d["bridge_send_cap_v"] = 1
    # A file from before providers: each model gets the provider the old name rule gave it. Done here
    # and not in a validator, because the merge onto the defaults below would fill in "anthropic" first.
    llm = raw.get("llm") if isinstance(raw, dict) else None
    if isinstance(llm, dict):
        for kind in ("fast", "smart"):
            if not llm.get(f"{kind}_provider") and llm.get(f"{kind}_model"):
                llm[f"{kind}_provider"] = legacy_provider(str(llm[f"{kind}_model"]))


def _migrate_modules(raw: dict | None, path, settings: Settings | None = None) -> bool:
    """One-time, versioned moves of older settings into `modules.<id>` (connor/modules/migrate.py).
    raw=None: a fresh install (nothing to move; just marks the migrations as done)."""
    try:
        from .modules import migrate
    except Exception:
        log.exception("settings migration unavailable")
        return False
    if raw is None:
        if settings is not None:
            settings.modules.migrated = list(migrate.ALL_STEPS)
        return False
    return migrate.migrate_raw(raw, path)


def _deep_merge(base: dict, patch: dict) -> dict:
    out = dict(base)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


class SettingsStore:
    """Thread-safe holder. `store.s` is the current immutable-ish Settings object."""

    def __init__(self, path=paths.SETTINGS_PATH):
        self.path = path
        self._lock = threading.Lock()
        self._listeners: list[Callable[[Settings, set[str]], Any]] = []
        self.s = self._load()

    def _load(self) -> Settings:
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                _migrate_raw(raw)
                migrated = _migrate_modules(raw, self.path)
                # merge onto defaults so new fields appear after upgrades
                merged = _deep_merge(Settings().model_dump(), raw)
                s = Settings.model_validate(merged, context={"lenient": True})
                if migrated:
                    self._save(s)
                return s
            except Exception as e:  # corrupt file -> keep a backup, use defaults
                log.error("settings.json invalid (%s); backing up and using defaults", e)
                self.path.rename(self.path.with_suffix(".bad.json"))
        s = Settings()
        _migrate_modules(None, self.path, settings=s)
        self._save(s)
        return s

    def revalidate(self) -> Settings:
        """Re-validate the current settings (after module settings models were (un)registered):
        new module sections get their defaults. Saved; listeners are not notified."""
        with self._lock:
            self.s = Settings.model_validate(self.s.model_dump(), context={"lenient": True})
            self._save(self.s)
            return self.s

    def _save(self, s: Settings) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(s.model_dump_json(indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def on_change(self, fn: Callable[[Settings, set[str]], Any]) -> None:
        self._listeners.append(fn)

    def off_change(self, fn: Callable[[Settings, set[str]], Any]) -> None:
        try:
            self._listeners.remove(fn)
        except ValueError:
            pass

    def update(self, patch: dict) -> Settings:
        with self._lock:
            old = self.s.model_dump()
            new = Settings.model_validate(_deep_merge(old, patch))
            changed = {k for k in old if old[k] != new.model_dump()[k]}
            self.s = new
            self._save(new)
        for fn in self._listeners:
            try:
                fn(new, changed)
            except Exception:
                log.exception("settings listener failed")
        return new

    def schema(self) -> dict:
        return Settings.model_json_schema()
