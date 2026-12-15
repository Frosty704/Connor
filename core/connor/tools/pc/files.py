"""File search: Everything (es.exe) -> Windows Search index -> bounded folder scan."""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

from ..base import ToolContext, ToolResult, tool
from . import _win

log = logging.getLogger(__name__)
CREATE_NO_WINDOW = 0x08000000

KIND_EXTS = {
    "document": {".pdf", ".doc", ".docx", ".odt", ".rtf", ".txt", ".md", ".xls", ".xlsx", ".csv", ".ppt", ".pptx"},
    "image": {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".heic", ".tif", ".tiff", ".svg"},
    "video": {".mp4", ".mkv", ".mov", ".avi", ".webm", ".wmv", ".m4v"},
    "audio": {".mp3", ".wav", ".flac", ".m4a", ".ogg", ".aac", ".wma", ".opus"},
    "archive": {".zip", ".7z", ".rar", ".tar", ".gz", ".xz"},
    "code": {".py", ".js", ".ts", ".cs", ".cpp", ".c", ".h", ".java", ".go", ".rs", ".json", ".html", ".css"},
}
KINDS = ["any", "file", "folder", *KIND_EXTS]
# System.Kind values understood by the Windows Search index
_SEARCH_KIND = {"document": "document", "image": "picture", "video": "video", "audio": "music", "folder": "folder"}


def user_folders() -> list[Path]:
    from .web import known_folder
    out = []
    for n in ("desktop", "documents", "downloads", "pictures", "videos", "music"):
        p = known_folder(n)
        if p and p.exists() and p not in out:
            out.append(p)
    return out


def _kind_ok(path: str, is_dir: bool, kind: str) -> bool:
    if kind in ("any", ""):
        return True
    if kind == "folder":
        return is_dir
    if kind == "file":
        return not is_dir
    return not is_dir and os.path.splitext(path)[1].lower() in KIND_EXTS.get(kind, set())


def _rank(query: str, items: list[dict]) -> list[dict]:
    now = time.time()
    for it in items:
        name = os.path.basename(it["path"].rstrip("\\"))
        stem = os.path.splitext(name)[0]
        s = max(_win.fuzzy_score(query, stem), _win.fuzzy_score(query, name))
        age_days = max(0.0, (now - (it.get("mtime") or 0)) / 86400)
        it["score"] = s + max(0.0, 0.08 - 0.002 * age_days)     # small boost for recent files
    return sorted(items, key=lambda x: -x["score"])


# --------------------------------------------------------------------------- backends
def find_es() -> str | None:
    p = shutil.which("es.exe") or shutil.which("es")
    if p:
        return p
    for base in (os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramFiles(x86)", ""),
                 os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs")):
        for sub in ("Everything", "Everything 1.5a", "voidtools\\Everything"):
            c = Path(base) / sub / "es.exe"
            if base and c.exists():
                return str(c)
    return None


def search_everything(es: str, query: str, kind: str, n: int) -> list[dict]:
    args = [es, "-n", str(max(n * 4, 40)), "-sort", "date-modified", "-sort-descending", "-full-path-and-name"]
    if kind == "folder":
        args.append("/ad")
    elif kind == "file" or kind in KIND_EXTS:
        args.append("/a-d")
    terms = query.split()
    if kind in KIND_EXTS:
        terms.append("ext:" + ";".join(e.lstrip(".") for e in KIND_EXTS[kind]))
    args += terms
    r = subprocess.run(args, capture_output=True, timeout=10, creationflags=CREATE_NO_WINDOW)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.decode(errors="replace").strip() or f"es.exe exit {r.returncode}")
    out = []
    for line in r.stdout.decode("utf-8", errors="replace").splitlines():
        p = line.strip()
        if not p:
            continue
        try:
            st = os.stat(p)
            out.append({"path": p, "is_dir": os.path.isdir(p), "mtime": st.st_mtime, "size": st.st_size})
        except OSError:
            continue
    return out


def _sql_escape(s: str) -> str:
    return s.replace("'", "''").replace("[", "[[]").replace("%", "[%]").replace("_", "[_]")


def search_index(query: str, kind: str, n: int) -> list[dict]:
    """Windows Search via the Search.CollatorDSO OLE DB provider (ADODB)."""
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    conds = [f"System.FileName LIKE '%{_sql_escape(t)}%'" for t in query.split() if t]
    if not conds:
        return []
    if kind in _SEARCH_KIND:
        conds.append(f"System.Kind = '{_SEARCH_KIND[kind]}'")
    elif kind == "file":
        conds.append("System.Kind <> 'folder'")
    sql = (f"SELECT TOP {max(n * 5, 50)} System.ItemPathDisplay, System.DateModified, System.Size, System.ItemType "
           f"FROM SYSTEMINDEX WHERE {' AND '.join(conds)} AND SCOPE='file:' ORDER BY System.DateModified DESC")
    conn = win32com.client.Dispatch("ADODB.Connection")
    conn.Open("Provider=Search.CollatorDSO;Extended Properties='Application=Windows';")
    try:
        rs = win32com.client.Dispatch("ADODB.Recordset")
        rs.Open(sql, conn)
        out = []
        while not rs.EOF:
            path = rs.Fields.Item("System.ItemPathDisplay").Value
            itype = (rs.Fields.Item("System.ItemType").Value or "").lower()
            mod = rs.Fields.Item("System.DateModified").Value
            size = rs.Fields.Item("System.Size").Value
            if path:
                try:
                    mtime = mod.timestamp() if mod else 0
                except Exception:
                    mtime = 0
                is_dir = itype in ("directory", "folder", "file folder") or os.path.isdir(path)
                out.append({"path": path, "is_dir": is_dir, "mtime": mtime, "size": int(size or 0)})
            rs.MoveNext()
        rs.Close()
        return out
    finally:
        conn.Close()


_SKIP_DIRS = {"node_modules", ".git", "__pycache__", ".venv", "venv", "$recycle.bin", "appdata"}


def search_scan(query: str, kind: str, n: int, budget_s: float = 4.0) -> list[dict]:
    terms = [t.lower() for t in query.split() if t]
    end = time.time() + budget_s
    out: list[dict] = []
    for root in user_folders():
        for dirpath, dirnames, filenames in os.walk(root):
            if time.time() > end:
                return out
            dirnames[:] = [d for d in dirnames if d.lower() not in _SKIP_DIRS and not d.startswith(".")]
            if dirpath[len(str(root)):].count(os.sep) >= 6:
                dirnames[:] = []
            for name, is_dir in [(d, True) for d in dirnames] + [(f, False) for f in filenames]:
                low = name.lower()
                if all(t in low for t in terms):
                    p = os.path.join(dirpath, name)
                    if not _kind_ok(p, is_dir, kind):
                        continue
                    try:
                        st = os.stat(p)
                    except OSError:
                        continue
                    out.append({"path": p, "is_dir": is_dir, "mtime": st.st_mtime, "size": st.st_size})
                    if len(out) >= n * 10:
                        return out
    return out


def find(query: str, kind: str = "any", max_results: int = 10) -> tuple[str, list[dict]]:
    kind = kind or "any"
    es = find_es()
    if es:
        try:
            items = search_everything(es, query, kind, max_results)
            return "Everything", _rank(query, [i for i in items if _kind_ok(i["path"], i["is_dir"], kind)])[:max_results]
        except Exception as e:
            log.info("Everything search failed: %s", e)
    try:
        items = search_index(query, kind, max_results)
        items = [i for i in items if _kind_ok(i["path"], i["is_dir"], kind)]
        if items:
            return "Windows Search", _rank(query, items)[:max_results]
    except Exception as e:
        log.info("Windows Search query failed: %s", e)
    items = search_scan(query, kind, max_results)
    return "folder scan", _rank(query, items)[:max_results]


def _fmt(it: dict) -> str:
    when = datetime.fromtimestamp(it["mtime"]).strftime("%Y-%m-%d") if it.get("mtime") else "?"
    if it.get("is_dir"):
        return f"- [folder] {it['path']} ({when})"
    size = it.get("size") or 0
    sz = f"{size / 1e6:.1f} MB" if size >= 1e6 else f"{max(1, size // 1000)} KB"
    return f"- {it['path']} ({sz}, {when})"


@tool(
    name="find_files",
    description=("Find files or folders on this PC by name (all words must appear in the name). Optional kind "
                 "filter: any, file, folder, document, image, video, audio, archive, code. Returns full paths with "
                 "size and modified date, best matches first. Open a result with open_path."),
    params={"type": "object", "properties": {
        "query": {"type": "string", "description": "Words from the file name, e.g. 'tax 2025'."},
        "kind": {"type": "string", "enum": KINDS},
        "max_results": {"type": "integer", "minimum": 1, "maximum": 50}},
        "required": ["query"]},
    category="pc",
)
async def find_files(ctx: ToolContext, query: str, kind: str = "any", max_results: int = 10) -> ToolResult:
    if kind not in KINDS:
        return ToolResult.error(f"kind must be one of {', '.join(KINDS)}")
    max_results = max(1, min(50, int(max_results)))
    backend, items = await ctx.run_sync(find, query, kind, max_results)
    if not items:
        return ToolResult.text(f"No {kind if kind != 'any' else ''} files matching '{query}' ({backend}).".replace("  ", " "))
    return ToolResult.text(f"{len(items)} result(s) via {backend}:\n" + "\n".join(_fmt(i) for i in items))


def recent(limit: int) -> list[dict]:
    import pythoncom
    import win32com.client
    pythoncom.CoInitialize()
    rec = Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Recent"
    lnks = sorted(rec.glob("*.lnk"), key=lambda p: p.stat().st_mtime, reverse=True)
    shell = win32com.client.Dispatch("WScript.Shell")
    out, seen = [], set()
    for l in lnks:
        if len(out) >= limit:
            break
        try:
            tgt = shell.CreateShortcut(str(l)).TargetPath
        except Exception:
            continue
        if not tgt or tgt.lower() in seen or not os.path.exists(tgt):
            continue
        seen.add(tgt.lower())
        isdir = os.path.isdir(tgt)
        out.append({"path": tgt, "is_dir": isdir, "mtime": l.stat().st_mtime,
                    "size": 0 if isdir else os.path.getsize(tgt)})
    return out


@tool(
    name="recent_files",
    description="Files and folders the user opened most recently (Windows 'Recent' list), newest first, with when they were opened.",
    params={"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 50}}},
    category="pc",
)
async def recent_files(ctx: ToolContext, limit: int = 10) -> ToolResult:
    items = await ctx.run_sync(recent, max(1, min(50, int(limit))))
    if not items:
        return ToolResult.text("No recent files found.")
    return ToolResult.text("Recently opened:\n" + "\n".join(_fmt(i) for i in items))
