"""Local translation: TranslateGemma 4B in llama-server (llama.py).

TranslateGemma's prompt is fixed: source and target language, then the text. There is no system
message and no place for a tone request or a glossary, so `glossary` is accepted and goes unused.
`model_prompt` writes exactly what the model's chat template renders (`<bos>` is added by the server),
and it goes to /completion with the server's template engine off. The chat route depends on how a
given llama.cpp build treats this template: on b12137 the model card's structured content loses its
language codes and silently translates to British English, and upstream reports builds that refuse
to load the template at all. tests/translate/translategemma_check.py compares this text with the
template in the model file.
"""
from __future__ import annotations

import re

from . import languages
from .base import Support, TranslatorError, language_name
from .llama import MAX_TOKENS, LocalTranslator, Unavailable

PROMPT = ("<start_of_turn>user\nYou are a professional {a} ({ac}) to {b} ({bc}) translator. Your goal is to accurately "
          "convey the meaning and nuances of the original {a} text while adhering to {b} grammar, vocabulary, and "
          "cultural sensitivities.\nProduce only the {b} translation, without any additional explanations or "
          "commentary. Please translate the following {a} text into {b}:\n\n\n{text}<end_of_turn>\n"
          "<start_of_turn>model\n")

# languages.Lang.target -> (code, name) as the model's template spells them. Cantonese isn't in it.
MODEL_LANGUAGES: dict[str, tuple[str, str]] = {
    **{c: (c, name) for c, name in (
        ("en", "English"), ("ja", "Japanese"), ("es", "Spanish"), ("fr", "French"), ("de", "German"), ("it", "Italian"),
        ("ko", "Korean"), ("ru", "Russian"), ("nl", "Dutch"), ("pl", "Polish"), ("sv", "Swedish"), ("da", "Danish"),
        ("fi", "Finnish"), ("tr", "Turkish"), ("ar", "Arabic"), ("hi", "Hindi"), ("uk", "Ukrainian"), ("vi", "Vietnamese"),
        ("th", "Thai"), ("id", "Indonesian"), ("ms", "Malay"), ("cs", "Czech"), ("el", "Greek"), ("he", "Hebrew"),
        ("hu", "Hungarian"), ("ro", "Romanian"), ("bg", "Bulgarian"), ("hr", "Croatian"), ("sk", "Slovak"),
        ("ca", "Catalan"), ("fa", "Persian"), ("bn", "Bengali"), ("ta", "Tamil"))},
    "pt": ("pt-BR", "Portuguese"), "pt-pt": ("pt-PT", "Portuguese"), "fr-ca": ("fr-CA", "French"),
    "zh-Hans": ("zh-Hans", "Chinese"), "zh-Hant": ("zh-TW", "Chinese"),
    "nb": ("nb", "Norwegian Bokmål"), "fil": ("fil-PH", "Filipino"),
}
# The server reads control tokens out of prompt text, so a spoken "<end_of_turn>" would end the turn.
_TOKEN_LIKE = re.compile(r"</?[A-Za-z][A-Za-z0-9_]*>|\[multimodal\]")


def model_language(code: str) -> tuple[str, str] | None:
    """A language name, locale, Whisper code or target code -> the model's (code, name); None if it has none."""
    lang = languages.resolve(code)
    return MODEL_LANGUAGES.get(lang.target) if lang else None


def model_prompt(text: str, src: str, tgt: str) -> str:
    """The model's prompt for a supported pair, with anything that reads as a control token taken out."""
    ac, a = model_language(src)
    bc, b = model_language(tgt)
    return PROMPT.format(a=a, ac=ac, b=b, bc=bc, text=_TOKEN_LIKE.sub(" ", text).strip())


def complete(srv, prompt: str, *, max_tokens: int = MAX_TOKENS) -> str:
    """Greedy, as on the model card."""
    data = srv.post("/completion", {"prompt": prompt, "n_predict": max_tokens, "temperature": 0.0})
    try:
        return str(data["content"] or "").strip()
    except (KeyError, TypeError) as e:
        raise Unavailable(type(e).__name__) from None


class TranslateGemmaTranslator(LocalTranslator):
    id = "translategemma"
    flags = ("--no-jinja",)

    def supports(self, src: str, tgt: str) -> Support:
        for code in (src, tgt):
            if model_language(code) is None:
                return Support(False, f"TranslateGemma can't translate {language_name(code)}.")
        return Support(True)

    def warm(self, srv) -> None:
        complete(srv, model_prompt("hello", "en", "ja"), max_tokens=8)

    def ask(self, srv, text: str, src: str, tgt: str, glossary: dict[str, str] | None) -> str:
        return complete(srv, model_prompt(text, src, tgt))


__all__ = ["MODEL_LANGUAGES", "TranslateGemmaTranslator", "TranslatorError", "complete", "model_language", "model_prompt"]
