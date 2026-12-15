"""TTS provider interface."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import AsyncIterator


class TTSError(Exception):
    """kind: auth | quota | rate | config | network | other. `fatal` errors disable the
    provider until keys/settings change; others are per-request."""

    def __init__(self, msg: str, kind: str = "other"):
        super().__init__(msg)
        self.kind = kind

    @property
    def fatal(self) -> bool:
        return self.kind in ("auth", "quota", "config")


@dataclass
class TTSOptions:
    style: str = ""          # Azure express-as style
    rate: str = "+0%"
    pitch: str = "+0%"
    model: str = ""          # ElevenLabs model id
    extra: dict = field(default_factory=dict)


class TTSProvider(ABC):
    name: str = "base"
    sample_rate: int = 24000     # PCM chunks are int16 mono at this rate

    @abstractmethod
    def available(self) -> bool:
        """Configured (keys present) and not disabled by a fatal error."""

    @property
    def unavailable_reason(self) -> str:
        return ""

    @abstractmethod
    def synthesize_stream(self, text: str, voice: str, opts: TTSOptions) -> AsyncIterator[bytes]:
        """Async iterator of int16 little-endian mono PCM chunks at self.sample_rate.
        Raises TTSError. Cancelling the consumer must stop synthesis."""

    @abstractmethod
    async def list_voices(self, refresh: bool = False) -> list[dict]:
        """[{id, name, locale, gender, styles, preview_url?, provider}]"""

    def reset(self) -> None:
        """Drop clients/caches that depend on keys (secrets changed)."""

    async def close(self) -> None:
        pass
