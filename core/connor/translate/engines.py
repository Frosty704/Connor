"""The translation engines a feature can offer, in one place. Settings use these ids; the renderer's
list is app/renderer/translate_engines.js, and a test keeps the two equal.

    azure            Azure Speech hears and translates, one cloud service
    gemma            Whisper + Gemma 4 E2B on this PC
    translategemma   Whisper + TranslateGemma 4B on this PC
    whisper_claude   Whisper on this PC, then Connor's fast model
"""
from __future__ import annotations

from typing import Literal

TranslateEngine = Literal["azure", "gemma", "translategemma", "whisper_claude"]
# engine setting -> core.services["translate"].lease(...). Azure isn't one: it also recognizes.
TRANSLATORS = {"gemma": "gemma", "translategemma": "translategemma", "whisper_claude": "llm"}
