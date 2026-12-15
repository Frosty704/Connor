"""Open URLs in the default browser and files/folders in their default app."""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

from ..base import ToolContext, ToolResult, tool

ALLOWED_SCHEMES = {"http", "https", "mailto"}
# Anything that executes code goes through open_app / run_powershell instead.
EXEC_EXTS = {".exe", ".bat", ".cmd", ".ps1", ".psm1", ".vbs", ".vbe", ".js", ".jse", ".wsf", ".wsh",
             ".msi", ".msp", ".com", ".scr", ".pif", ".hta", ".cpl", ".msc", ".reg", ".jar",
             ".appref-ms", ".application", ".gadget", ".inf", ".scf", ".lnk", ".url", ".library-ms"}
_DOMAIN = re.compile(r"^(?:[a-z0-9-]+\.)+[a-z]{2,}(?::\d+)?(?:[/?#].*)?$", re.I)


def normalize_url(url: str) -> str:
    """Validate + normalize. Bare domains get https://. Raises ValueError."""
    u = (url or "").strip()
    if not u:
        raise ValueError("empty URL")
    if any(c in u for c in "\r\n\t\x00") or " " in u.split("?")[0]:
        raise ValueError("URL contains whitespace/control characters")
    if not re.match(r"^[a-z][a-z0-9+.-]*:", u, re.I):
        if _DOMAIN.match(u) or u.lower().startswith("localhost"):
            u = "https://" + u
        else:
            raise ValueError("not a URL (no scheme and not a domain)")
    parts = urlsplit(u)
    if parts.scheme.lower() not in ALLOWED_SCHEMES:
        raise ValueError(f"scheme '{parts.scheme}:' not allowed (only http, https, mailto)")
    if parts.scheme.lower() in ("http", "https") and not parts.netloc:
        raise ValueError("URL has no host")
    if parts.scheme.lower() == "mailto" and "@" not in parts.path:
        raise ValueError("mailto needs an address")
    return u


def known_folder(name: str) -> Path | None:
    key = name.strip().lower().rstrip("/\\")
    ids = {"desktop": "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}", "documents": "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}",
           "downloads": "{374DE290-123F-4565-9164-39C4925E467B}", "pictures": "{33E28130-4E1E-4676-835A-98395C3BC3BB}",
           "videos": "{18989B1D-99B5-455B-841C-AB7C74E4DDFC}", "music": "{4BD8D571-6D19-48D3-BE97-422220080E43}"}
    key = {"my documents": "documents", "download": "downloads", "photos": "pictures",
           "my pictures": "pictures", "video": "videos"}.get(key, key)
    if key in ("home", "user", "user folder", "~"):
        return Path.home()
    if key not in ids:
        return None
    try:
        from win32com.shell import shell
        import pywintypes
        return Path(shell.SHGetKnownFolderPath(pywintypes.IID(ids[key]), 0, None))
    except Exception:
        p = Path.home() / key.capitalize()
        return p if p.exists() else None


def resolve_path(path: str) -> Path:
    kf = known_folder(path)
    if kf:
        return kf
    p = Path(os.path.expandvars(os.path.expanduser(path.strip().strip('"'))))
    return p.resolve() if p.exists() else p


def is_executable_path(p: Path) -> bool:
    return p.suffix.lower() in EXEC_EXTS or any(p.name.lower().endswith(e) for e in EXEC_EXTS)


@tool(
    name="open_url",
    description=("Open a web page or mailto: link in the user's default browser/mail app. Only http, https "
                 "and mailto are allowed; bare domains like 'youtube.com' are fine. Returns the URL opened."),
    params={"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]},
    category="pc",
)
async def open_url(ctx: ToolContext, url: str) -> ToolResult:
    try:
        u = normalize_url(url)
    except ValueError as e:
        return ToolResult.error(f"Refused to open '{url}': {e}.")
    await ctx.run_sync(os.startfile, u)
    return ToolResult.text(f"Opened {u}")


@tool(
    name="open_path",
    description=("Open a folder in File Explorer or a document/media file in its default app. Accepts full "
                 "paths, %ENV% vars, ~, or known folders ('Downloads', 'Documents', 'Desktop', 'Pictures', "
                 "'Videos', 'Music'). reveal=true shows the item selected in its folder instead of opening it. "
                 "Refuses to run programs/scripts (.exe, .bat, .ps1, .cmd, .vbs, .msi, .lnk...) - use open_app "
                 "for programs."),
    params={"type": "object", "properties": {
        "path": {"type": "string"},
        "reveal": {"type": "boolean", "description": "Show it in Explorer instead of opening. Default false."}},
        "required": ["path"]},
    category="pc",
)
async def open_path(ctx: ToolContext, path: str, reveal: bool = False) -> ToolResult:
    p = resolve_path(path)
    if not p.exists():
        return ToolResult.error(f"Path not found: {p}")
    if reveal:
        await ctx.run_sync(subprocess.Popen, ["explorer.exe", f"/select,{p}"])
        return ToolResult.text(f"Showing {p} in File Explorer.")
    if p.is_file() and is_executable_path(p):
        return ToolResult.error(f"Refused: {p.name} is a program/script. Use open_app for apps, or reveal=true "
                                "to show it in its folder.")
    if p.is_dir():
        await ctx.run_sync(subprocess.Popen, ["explorer.exe", str(p)])
        return ToolResult.text(f"Opened folder {p}")
    await ctx.run_sync(os.startfile, str(p))
    return ToolResult.text(f"Opened {p}")
