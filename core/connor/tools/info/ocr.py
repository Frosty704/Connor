"""Offline OCR with Windows.Media.Ocr."""
from __future__ import annotations

import logging

from ..base import ToolContext, ToolResult, tool
from ._common import IMAGE_SOURCES, ImageSourceError, capture_url, load_image

log = logging.getLogger(__name__)

MAX_CHARS = 6000
NO_SPACE_LANGS = ("ja", "zh", "th", "lo", "km", "my")


def installed_languages() -> list[str]:
    from winrt.windows.media.ocr import OcrEngine
    try:
        return [lang.language_tag for lang in OcrEngine.available_recognizer_languages]
    except Exception:
        return []


def _engine(language: str | None):
    """-> (engine, tag, note). note explains a fallback."""
    from winrt.windows.globalization import Language
    from winrt.windows.media.ocr import OcrEngine

    note = ""
    if language:
        tags = installed_languages()
        want = language.strip()
        # match 'ja' to 'ja-JP' and 'en' to 'en-US' either direction
        match = next((t for t in tags if t.lower() == want.lower()), None) or \
            next((t for t in tags if t.lower().split("-")[0] == want.lower().split("-")[0]), None)
        if match:
            try:
                lang = Language(match)
                if OcrEngine.is_language_supported(lang):
                    eng = OcrEngine.try_create_from_language(lang)
                    if eng is not None:
                        return eng, match, ""
            except Exception as e:
                log.info("OCR language %s failed: %s", match, e)
        note = (f"OCR language '{want}' is not installed (installed: {', '.join(tags) or 'none'}); "
                f"add it in Windows Settings > Time & language > Language & region (with optical character "
                f"recognition). Used the default instead. ")
    eng = OcrEngine.try_create_from_user_profile_languages()
    if eng is None:
        tags = installed_languages()
        if tags:
            eng = OcrEngine.try_create_from_language(Language(tags[0]))
    if eng is None:
        raise RuntimeError("no Windows OCR language is installed")
    return eng, eng.recognizer_language.language_tag, note


def _prepare(img):
    """Gray8 bytes sized within OCR limits (upscale tiny crops for accuracy)."""
    from PIL import Image
    from winrt.windows.media.ocr import OcrEngine

    g = img.convert("L")
    limit = int(OcrEngine.max_image_dimension or 10000)
    if max(g.size) > limit:
        g.thumbnail((limit, limit), Image.LANCZOS)
    elif max(g.size) < 600:
        f = min(3, max(2, 1200 // max(1, max(g.size))))
        g = g.resize((g.width * f, g.height * f), Image.LANCZOS)
    return g


async def ocr_image(img, language: str | None = None) -> tuple[str, str, str]:
    """-> (text, language_tag, note). Must run on an asyncio loop (WinRT async ops are awaitable)."""
    from winrt.windows.graphics.imaging import BitmapPixelFormat, SoftwareBitmap
    from winrt.windows.storage.streams import DataWriter

    eng, tag, note = _engine(language)
    g = _prepare(img)
    dw = DataWriter()
    dw.write_bytes(g.tobytes())
    bmp = SoftwareBitmap.create_copy_from_buffer(dw.detach_buffer(), BitmapPixelFormat.GRAY8, g.width, g.height)
    res = await eng.recognize_async(bmp)
    joiner = "" if tag.lower().split("-")[0] in NO_SPACE_LANGS else " "
    lines = [joiner.join(w.text for w in line.words) for line in res.lines]
    return "\n".join(x for x in lines if x.strip()), tag, note


@tool(
    name="read_text",
    description=(
        "Extract printed text from an image with offline Windows OCR (exact characters: signs, menus, "
        "error dialogs, documents, foreign text to translate). Image: `capture_id`, or `source` = "
        "'latest_capture' (VR hand-frame / screenshot from the last 10 min), 'desktop' (fresh screenshot of all "
        "monitors) or 'clipboard'; default latest capture, else desktop. `language`: BCP-47 tag of the text "
        "(e.g. 'ja', 'de'); default = user's languages. Returns the text line by line and shows an OCR card. "
        "For understanding the scene/layout rather than exact text use look_at_capture."
    ),
    params={
        "type": "object",
        "properties": {
            "capture_id": {"type": "string"},
            "source": {"type": "string", "enum": IMAGE_SOURCES},
            "language": {"type": "string", "description": "e.g. 'en', 'ja', 'zh-Hans', 'de'"},
        },
        "required": [],
    },
    category="info",
)
async def read_text(ctx: ToolContext, capture_id: str = "", source: str = "", language: str = "") -> ToolResult:
    try:
        img, cap = await load_image(ctx, capture_id or None, source or None)
    except ImageSourceError as e:
        return ToolResult.error(str(e))
    try:
        text, tag, note = await ocr_image(img, language or None)
    except Exception as e:
        log.exception("OCR failed")
        return ToolResult.error(f"OCR failed: {type(e).__name__}: {e}")
    where = f"capture {cap.id} ({cap.source})" if cap else "image"
    if not text.strip():
        return ToolResult.text(f"{note}No text found in {where} (OCR language {tag}).")
    await ctx.card("ocr", {"text": text, "image_url": capture_url(ctx, cap)})
    shown = text if len(text) <= MAX_CHARS else text[:MAX_CHARS] + f"\n…[{len(text) - MAX_CHARS} more chars]"
    return ToolResult.text(f"{note}Text in {where} (OCR {tag}):\n{shown}")
