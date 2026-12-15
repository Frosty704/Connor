"""Read QR codes / barcodes (zxing-cpp) and generate QR codes (qrcode)."""
from __future__ import annotations

import hashlib
import logging
import re

from ... import paths
from ..base import ToolContext, ToolResult, tool
from ._common import IMAGE_SOURCES, ImageSourceError, capture_url, load_image

log = logging.getLogger(__name__)

URL_RE = re.compile(r"^(https?://|www\.)\S+$", re.I)


def is_url(text: str) -> bool:
    return bool(URL_RE.match((text or "").strip()))


def describe(text: str) -> str:
    """Human summary for structured payloads (Wi-Fi, contacts, geo, mail...)."""
    t = text.strip()
    if t.upper().startswith("WIFI:"):
        fields = dict(re.findall(r"([STPH]):((?:\\.|[^;])*)", t[5:]))
        ssid = fields.get("S", "?").replace("\\", "")
        sec = fields.get("T", "open") or "open"
        pw = fields.get("P", "").replace("\\", "")
        return f"Wi-Fi network '{ssid}' ({sec})" + (f", password '{pw}'" if pw else ", no password")
    if t.upper().startswith("BEGIN:VCARD"):
        name = re.search(r"^FN:(.*)$", t, re.M)
        return "Contact card" + (f" for {name.group(1).strip()}" if name else "")
    if t.lower().startswith("mailto:"):
        return f"Email address {t[7:].split('?')[0]}"
    if t.lower().startswith("tel:"):
        return f"Phone number {t[4:]}"
    if t.lower().startswith("geo:"):
        return f"Map location {t[4:]}"
    if is_url(t):
        return f"Link {t}"
    return ""


def decode(img) -> list[tuple[str, str]]:
    """-> [(text, format)] trying the image as-is, then grayscale-upscaled."""
    import zxingcpp
    from PIL import Image, ImageOps

    def run(im):
        out = []
        for r in zxingcpp.read_barcodes(im):
            if r.valid and r.text:
                out.append((r.text, str(r.format)))
        return out

    res = run(img.convert("RGB"))
    if not res:
        g = ImageOps.grayscale(img)
        if max(g.size) < 1200:
            g = g.resize((g.width * 2, g.height * 2), Image.LANCZOS)
        res = run(ImageOps.autocontrast(g))
    return list(dict.fromkeys(res))


@tool(
    name="read_qr",
    description=(
        "Find and decode QR codes and barcodes (all common formats: QR, EAN/UPC, Code128, DataMatrix, PDF417, "
        "Aztec...) in an image. Image: `capture_id`, or `source` = 'latest_capture' (VR hand-frame / screenshot "
        "from the last 10 min), 'desktop' (fresh screenshot of all monitors) or 'clipboard'. Default: latest "
        "capture, else desktop. Returns each decoded text, its format and what it is (link, Wi-Fi login...). "
        "Never open decoded links unless the user asks."
    ),
    params={
        "type": "object",
        "properties": {
            "capture_id": {"type": "string", "description": "Specific capture id"},
            "source": {"type": "string", "enum": IMAGE_SOURCES},
        },
        "required": [],
    },
    category="info",
)
async def read_qr(ctx: ToolContext, capture_id: str = "", source: str = "") -> ToolResult:
    try:
        img, cap = await load_image(ctx, capture_id or None, source or None)
    except ImageSourceError as e:
        return ToolResult.error(str(e))
    try:
        codes = await ctx.run_sync(decode, img)
    except Exception as e:
        return ToolResult.error(f"Barcode decoding failed: {type(e).__name__}: {e}")
    where = f"capture {cap.id} ({cap.source})" if cap else "image"
    if not codes:
        return ToolResult.text(f"No QR code or barcode found in {where}.")
    url = capture_url(ctx, cap)
    lines = [f"Found {len(codes)} code(s) in {where}:"]
    for text, fmt in codes[:6]:
        await ctx.card("qr", {"mode": "read", "text": text, "image_url": url, "is_url": is_url(text)})
        d = describe(text)
        lines.append(f"- [{fmt}] {text[:500]}" + (f" — {d}" if d and not d.startswith('Link') else ""))
    return ToolResult.text("\n".join(lines))


def _make_png(text: str, path) -> None:
    import qrcode
    from qrcode.constants import ERROR_CORRECT_M

    qr = qrcode.QRCode(error_correction=ERROR_CORRECT_M, box_size=10, border=3)
    qr.add_data(text)
    qr.make(fit=True)
    qr.make_image(fill_color="black", back_color="white").save(path)


@tool(
    name="make_qr",
    description=(
        "Generate a QR code for text, a URL, or a Wi-Fi login ('WIFI:S:<ssid>;T:WPA;P:<password>;;') and show "
        "it on the desktop and VR panel so the user can scan it with their phone. Returns a confirmation."
    ),
    params={
        "type": "object",
        "properties": {"text": {"type": "string", "description": "Content to encode (max ~2000 chars)"}},
        "required": ["text"],
    },
    category="info",
)
async def make_qr(ctx: ToolContext, text: str) -> ToolResult:
    text = (text or "").strip()
    if not text:
        return ToolResult.error("text is empty")
    if len(text) > 2500:
        return ToolResult.error("text too long for a scannable QR code (max ~2500 chars)")
    out_dir = paths.CACHE / "qr"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / (hashlib.sha1(text.encode("utf-8")).hexdigest()[:16] + ".png")
    try:
        if not path.exists():
            await ctx.run_sync(_make_png, text, path)
    except Exception as e:
        return ToolResult.error(f"QR generation failed: {type(e).__name__}: {e}")
    await ctx.card("qr", {"mode": "generated", "text": text, "image_url": ctx.file_url(path), "is_url": is_url(text)})
    d = describe(text)
    return ToolResult.text(f"QR code shown on screen{' (' + d + ')' if d else ''}.")
