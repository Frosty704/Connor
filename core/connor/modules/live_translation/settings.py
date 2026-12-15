"""settings.modules.live_translation"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from ...config import advanced
from ...translate import TranslateEngine


class LiveTranslationSettings(BaseModel):
    # who hears and translates: connor/translate/engines.py
    engine: TranslateEngine = Field("azure", title="Translation engine")
    # with From set to Auto-detect, Whisper picks among these and the target language: an open
    # guess is poor on noisy speech, and each extra language adds room for mistakes
    auto_languages: list[str] = Field(default_factory=lambda: ["en", "ja"], title="Auto-detect chooses between")
    # live subtitles in VR: a bar below the view (VR core's subtitle overlay), fades after silence
    vr_subtitles: bool = Field(True, title="VR subtitles", description="Show live subtitles in front of me in VR")
    vr_subtitle_distance_m: float = advanced(0.9, group="Live translation", title="Subtitle distance",
                                             description="How far in front of you the VR subtitles float, in metres.",
                                             ge=0.5, le=2.0)
    vr_subtitle_size: Literal["small", "medium", "large"] = Field("medium", title="Subtitle size")
