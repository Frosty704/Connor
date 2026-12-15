"""Text translation shared by core features and modules, which reach it through
core.services["translate"] (service.py). docs/modules.md describes the interface."""
from .base import Support, Translation, Translator, TranslatorError
from .engines import TRANSLATORS, TranslateEngine

__all__ = ["Support", "TRANSLATORS", "TranslateEngine", "Translation", "Translator", "TranslatorError"]
