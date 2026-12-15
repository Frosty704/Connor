"""Live translation: continuous subtitles of what the user hears (the shared "Listen to" device),
via Azure Speech translation or local recognition plus a translator.

Pieces: session.py (the one shared session, its live card and persisted transcript),
interpreter.py (Azure TranslationRecognizer on core capture), local_interpreter.py (Silero, STT and
a core translator), tools.py (start_translation / stop_translation / translation_status),
service.py (hub commands + VR subtitle controller using the VR core's subtitle-bar overlay API),
subtitles.py (bar layout). Card "live_translation" (updates itself from interpreter.* events). The
VRChat module, when on, picks the final lines up from the same events (no import between the two).
Each engine has its own needs (service.backend_ready): the Azure Speech key + region, the local
translator's files, or the fast model's API key.
"""
from __future__ import annotations

from ..base import CardKind, Module, Status
from .settings import LiveTranslationSettings

PROMPT = ("- Live translation (continuous subtitles of what the user hears, until stopped): "
          "start_translation / stop_translation / translation_status. Ask which language to translate into "
          "if they didn't say. To translate a piece of text once, translate it yourself (show_translation).")


class LiveTranslationModule(Module):
    id = "live_translation"
    name = "Live translation"
    description = ("Live subtitles: translates what you hear on the PC (games, videos, calls, VR) into a live "
                   "box in the chat and a subtitle bar in VR.")
    version = "1.0"
    default_enabled = False                     # its default engine needs an Azure Speech key; installs that had it on keep it (migrate.py)
    settings_model = LiveTranslationSettings
    tools = ["connor.modules.live_translation.tools"]
    cards = [CardKind("live_translation", "live", shareable=False)]    # no VR pop-up: the subtitle bar shows it
    ui = {"order": 40}

    async def start(self, ctx) -> None:
        from .service import TranslationService
        await ctx.add_service(TranslationService(ctx.core))

    def prompt(self, ctx) -> str:
        return PROMPT

    def status(self, ctx) -> Status:
        from .service import NOT_READY
        svc = ctx.service("live_translation")
        if svc is None:
            return Status("err", "Not running")
        st = svc.translation.status()
        if st["running"]:
            frm = "auto" if st["from_lang"] == "auto" else st["from_name"]
            return Status("on", f"Translating {frm} → {st['to_name']}")
        ok, why = svc.backend_ready()
        if not ok:
            return Status("warn", NOT_READY[svc.engine()], why)
        return Status("on", "Ready")


MODULE = LiveTranslationModule()
