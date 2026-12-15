"""App index + launching/closing apps.

Sources:
* Start Menu shortcuts (.lnk / .url) from ProgramData and AppData.
* `Get-StartApps` (UWP/Store apps and anything else Windows lists) -> AUMIDs,
  launched with `explorer.exe shell:AppsFolder\\<AUMID>`.
* Steam library (libraryfolders.vdf + appmanifest_*.acf) -> steam://rungameid/<id>.

SteamVR is indexed but never launchable from here: the user starts it themselves.
The index is cached in data/cache/apps.json and refreshed in the background when
older than a day.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import threading
import time
from pathlib import Path

from ... import app_usage, names, paths
from ..base import ToolContext, ToolResult, tool
from . import _win

log = logging.getLogger(__name__)

CACHE_PATH = paths.CACHE / "apps.json"
MAX_AGE_S = 24 * 3600
STEAMVR_APPID = "250820"
CREATE_NO_WINDOW = 0x08000000

ALIASES: dict[str, str] = {
    "chrome": "google chrome", "google": "google chrome", "edge": "microsoft edge",
    "firefox": "firefox", "vscode": "visual studio code", "vs code": "visual studio code",
    "code": "visual studio code", "visual studio": "visual studio 2022",
    "explorer": "file explorer", "files": "file explorer", "file manager": "file explorer",
    "calc": "calculator", "terminal": "terminal", "cmd": "command prompt",
    "command line": "command prompt", "powershell": "windows powershell",
    "task manager": "task manager", "settings": "settings", "control panel": "control panel",
    "word": "word", "excel": "excel", "powerpoint": "powerpoint", "outlook": "outlook",
    "teams": "microsoft teams", "obs": "obs studio", "paint": "paint", "snipping": "snipping tool",
    "store": "microsoft store", "xbox": "xbox", "photos": "photos", "notepad++": "notepad++",
}

_JUNK = re.compile(r"\b(uninstall|uninstaller|readme|read me|release notes|documentation|manual|"
                   r"website|web site|license|changelog|help|support|repair|what'?s new)\b", re.I)

_STEAM_NOT_GAMES = {"228980", "1070560", "1391110", "1628350", "1493710", "1826330", "2180100",
                    "961940", "1054830", "1113280", "1245040", "1420170", "1580130", "2348590"}

STEAMVR_PROCS = ("vrserver", "vrstartup", "vrmonitor", "vrcompositor", "vrdashboard")


def is_steamvr(entry_or_text) -> bool:
    """True for anything that would start SteamVR (by name, appid, target or URL)."""
    if isinstance(entry_or_text, dict):
        e = entry_or_text
        if str(e.get("appid") or "") == STEAMVR_APPID:
            return True
        text = " ".join(str(e.get(k) or "") for k in ("name", "target", "args", "url", "aumid"))
    else:
        text = str(entry_or_text)
    t = text.lower()
    if "steamvr" in t.replace(" ", "") or f"/{STEAMVR_APPID}" in t or f"rungameid/{STEAMVR_APPID}" in t:
        return True
    return any(p in t for p in STEAMVR_PROCS)


# --------------------------------------------------------------------------- scanning
def _start_menu_dirs() -> list[Path]:
    dirs = [Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / r"Microsoft\Windows\Start Menu\Programs",
            Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs"]
    return [d for d in dirs if d.is_dir()]


def _read_url_file(p: Path) -> str:
    try:
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.lower().startswith("url="):
                return line[4:].strip()
    except Exception:
        pass
    return ""


def scan_start_menu() -> list[dict]:
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    shell = win32com.client.Dispatch("WScript.Shell")
    out: list[dict] = []
    for root in _start_menu_dirs():
        for p in root.rglob("*"):
            ext = p.suffix.lower()
            if ext not in (".lnk", ".url"):
                continue
            name = p.stem
            if _JUNK.search(name):
                continue
            e = {"name": name, "kind": "shortcut", "path": str(p), "target": "", "args": ""}
            if ext == ".lnk":
                try:
                    sc = shell.CreateShortcut(str(p))
                    e["target"], e["args"] = sc.TargetPath or "", sc.Arguments or ""
                except Exception:
                    pass
                tl = e["target"].lower()
                if tl.endswith((".chm", ".txt", ".pdf", ".htm", ".html", ".rtf")):
                    continue
            else:
                e["url"] = _read_url_file(p)
                m = re.search(r"steam://rungameid/(\d+)", e["url"])
                if m:
                    e["appid"] = m.group(1)
                if not e["url"] or not re.match(r"^[a-z][a-z0-9+.-]*://", e["url"], re.I):
                    continue
                if e["url"].lower().startswith(("http://", "https://")):
                    continue        # web links, not apps
            out.append(e)
    return out


def scan_start_apps() -> list[dict]:
    """`Get-StartApps` -> [{name, aumid}] (UWP apps have '!' in the AUMID)."""
    cmd = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
           "Get-StartApps | Select-Object Name,AppID | ConvertTo-Json -Compress")
    r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", cmd],
                       capture_output=True, timeout=60, creationflags=CREATE_NO_WINDOW)
    raw = r.stdout.decode("utf-8", errors="replace").strip()
    if not raw:
        return []
    data = json.loads(raw)
    if isinstance(data, dict):
        data = [data]
    out = []
    for d in data:
        name, aumid = (d.get("Name") or "").strip(), (d.get("AppID") or "").strip()
        if not name or not aumid or _JUNK.search(name):
            continue
        if aumid.lower().startswith(("http://", "https://")):
            continue
        out.append({"name": name, "kind": "uwp" if "!" in aumid else "startapp", "aumid": aumid})
    return out


def parse_vdf(text: str) -> dict:
    """Minimal Valve KeyValues parser (quoted keys/values, nested braces)."""
    tokens = re.findall(r'"((?:[^"\\]|\\.)*)"|([{}])', text)
    stack: list[dict] = [{}]
    key: str | None = None
    for quoted, brace in tokens:
        if brace == "{":
            new: dict = {}
            stack[-1][key or ""] = new
            stack.append(new)
            key = None
        elif brace == "}":
            if len(stack) > 1:
                stack.pop()
            key = None
        else:
            val = quoted.replace("\\\\", "\\").replace('\\"', '"')
            if key is None:
                key = val
            else:
                stack[-1][key] = val
                key = None
    return stack[0]


def steam_root() -> Path | None:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
            p = Path(winreg.QueryValueEx(k, "SteamPath")[0])
            if p.is_dir():
                return p
    except Exception:
        pass
    p = Path(r"C:\Program Files (x86)\Steam")
    return p if p.is_dir() else None


def scan_steam(root: Path | None = None) -> list[dict]:
    root = root or steam_root()
    if not root:
        return []
    libs = {Path(root)}
    vdf = Path(root) / "steamapps" / "libraryfolders.vdf"
    if vdf.exists():
        data = parse_vdf(vdf.read_text(encoding="utf-8", errors="ignore"))
        folders = data.get("libraryfolders") or data.get("LibraryFolders") or {}
        for v in folders.values():
            p = v.get("path") if isinstance(v, dict) else v
            if isinstance(p, str) and p:
                libs.add(Path(p))
    out, seen = [], set()
    for lib in libs:
        for acf in (lib / "steamapps").glob("appmanifest_*.acf"):
            try:
                st = parse_vdf(acf.read_text(encoding="utf-8", errors="ignore")).get("AppState", {})
            except Exception:
                continue
            appid, name = str(st.get("appid", "")), st.get("name", "")
            if not appid or not name or appid in seen or appid in _STEAM_NOT_GAMES:
                continue
            if re.search(r"redistributable|proton|steam linux runtime|steamworks", name, re.I):
                continue
            seen.add(appid)
            try:
                last = int(st.get("LastPlayed") or 0)
            except ValueError:
                last = 0
            out.append({"name": name, "kind": "steam", "appid": appid, "last_played": last})
    return out


_SKIP_PROGRAM_DIRS = re.compile(r"^(windows|microsoft|common files|internet explorer|modifiablewindowsapps|"
                                r"reference assemblies|msbuild|dotnet|uninstall information|package cache)", re.I)
_JUNK_EXE = re.compile(r"(unins|setup|install|updat|crash|report|helper|elevat|associat|service|\bsvc\b|"
                       r"daemon|agent|repair|register|diagnos|benchmark)", re.I)


def _program_roots() -> list[Path]:
    roots = [os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)"),
             os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs") if os.environ.get("LOCALAPPDATA") else None]
    out: list[Path] = []
    for r in roots:
        if r and Path(r).is_dir() and Path(r) not in out:
            out.append(Path(r))
    return out


def scan_program_dirs(roots: list[Path] | None = None) -> list[dict]:
    """Apps installed without a Start Menu shortcut (e.g. portable tools): `<root>\\<Folder>\\<Folder>.exe`.
    Only exes named like their folder count, so helpers and tools don't flood the index."""
    out: list[dict] = []
    for root in roots if roots is not None else _program_roots():
        try:
            folders = [e for e in os.scandir(root) if e.is_dir() and not _SKIP_PROGRAM_DIRS.match(e.name)]
        except OSError:
            continue
        for f in folders:
            fkey = re.sub(r"[^a-z0-9]", "", f.name.lower())
            if len(fkey) < 3:
                continue
            try:
                exes = [e for e in os.scandir(f.path) if e.is_file() and e.name.lower().endswith(".exe")]
            except OSError:
                continue
            exact, near = None, []
            for e in exes:
                stem = e.name[:-4]
                if _JUNK_EXE.search(stem):
                    continue
                skey = re.sub(r"[^a-z0-9]", "", stem.lower())
                if skey == fkey:
                    exact = e.path
                elif len(skey) >= 3 and (skey.startswith(fkey) or fkey.startswith(skey)):
                    near.append((len(skey), e.path))
            # one entry per folder: Folder\Folder.exe, else the closest-named exe
            path = exact or (min(near)[1] if near else None)
            if path:
                out.append({"name": f.name, "kind": "exe", "target": path, "args": ""})
    return out


def build_index(include_steam: bool = True) -> dict:
    t0 = time.time()
    apps: list[dict] = []
    counts = {}
    for label, fn in (("start_menu", scan_start_menu), ("start_apps", scan_start_apps),
                      ("steam", scan_steam if include_steam else (lambda: [])),
                      ("program_dirs", scan_program_dirs)):
        try:
            items = fn()
        except Exception as e:
            log.warning("app scan %s failed: %s", label, e)
            items = []
        counts[label] = len(items)
        apps.extend(items)
    # dedupe: same normalized name + kind family -> keep first (shortcut beats start-app);
    # a Program Files exe that a shortcut already points at is dropped
    shortcut_targets = {os.path.normcase(a["target"]) for a in apps if a.get("target") and a["kind"] != "exe"}
    dedup: dict[tuple, dict] = {}
    for a in apps:
        if a["kind"] == "exe" and os.path.normcase(a["target"]) in shortcut_targets:
            continue
        a["launchable"] = not is_steamvr(a)
        if not a["launchable"]:
            a["blocked"] = "SteamVR must be started by the user"
        key = (_win.norm(a["name"]), "steam" if a["kind"] == "steam" else "app")
        if key in dedup:
            prev = dedup[key]
            if a.get("aumid") and not prev.get("aumid"):
                prev["aumid"] = a["aumid"]
            continue
        dedup[key] = a
    idx = {"built": time.time(), "counts": counts, "apps": list(dedup.values()),
           "build_s": round(time.time() - t0, 2)}
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = CACHE_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(idx, ensure_ascii=False), encoding="utf-8")
        tmp.replace(CACHE_PATH)
    except Exception:
        log.warning("could not write app cache", exc_info=True)
    return idx


# --------------------------------------------------------------------------- index holder
class AppIndex:
    def __init__(self) -> None:
        self._idx: dict | None = None
        self._lock = threading.Lock()
        self._bg: threading.Thread | None = None

    def _load_cache(self) -> dict | None:
        try:
            return json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        except Exception:
            return None

    def get(self, rebuild: bool = False) -> dict:
        with self._lock:
            if self._idx is None and not rebuild:
                self._idx = self._load_cache()
            if self._idx is None or rebuild:
                self._idx = build_index()
            return self._idx

    def age(self) -> float:
        idx = self._idx or self._load_cache()
        return time.time() - idx.get("built", 0) if idx else float("inf")

    def refresh_in_background(self, force: bool = False) -> None:
        if self._bg and self._bg.is_alive():
            return
        if not force and self.age() < MAX_AGE_S:
            return

        def run():
            try:
                idx = build_index()
                with self._lock:
                    self._idx = idx
                log.info("app index rebuilt: %s", idx["counts"])
            except Exception:
                log.exception("background app index failed")
        self._bg = threading.Thread(target=run, name="app-index", daemon=True)
        self._bg.start()

    def apps(self) -> list[dict]:
        return self.get().get("apps", [])


index = AppIndex()


def match_apps(query: str, apps: list[dict], limit: int = 5) -> list[tuple[float, dict]]:
    """Ranked index entries for a spoken/typed name: spelling, number-normalised and
    sound-alike matching (names.name_score), so 'note pad' / 'notepad three' -> Notepad3."""
    q = query.strip()
    alias = ALIASES.get(_win.norm(q)) or ALIASES.get(q.lower())
    scored = []
    for a in apps:
        s = names.name_score(q, a["name"])
        if alias:
            a_s = _win.fuzzy_score(alias, a["name"])
            # a known nickname ('obs' -> OBS Studio) is decisive, not one guess among many
            s = max(s, 0.98 + (a_s - 0.9) * 0.1 if a_s >= 0.9 else a_s - 0.01)
        tgt = os.path.splitext(os.path.basename(a.get("target") or ""))[0]
        if tgt:
            s = max(s, names.name_score(q, tgt) - 0.03)
        if a["kind"] == "steam":
            s -= 0.01           # tie-break toward installed desktop apps
        scored.append((s, a))
    scored.sort(key=lambda x: -x[0])
    return [x for x in scored[:limit] if x[0] >= names.SUGGEST]


def _same_app(a: dict, b: dict) -> bool:
    """`b` is no real alternative to the top match `a`: same name (app + Steam entry), same
    exe, or a variant of it ('Discord' beats 'Discord Canary' when 'Discord' scored best)."""
    na, nb = _win.norm(a["name"]), _win.norm(b["name"])
    if na == nb or (na and nb.startswith(na + " ")):
        return True
    ta, tb = a.get("target") or "", b.get("target") or ""
    return bool(ta) and os.path.normcase(ta) == os.path.normcase(tb) and a.get("args", "") == b.get("args", "")


def _kind_label(a: dict) -> str:
    return {"steam": "Steam game", "uwp": "Store app"}.get(a["kind"], "app")


def choose_app(query: str, apps: list[dict]) -> tuple[dict | None, list[dict], list[tuple[float, dict]]]:
    """-> (entry to open | None, 'did you mean' options, ranking)."""
    matches = match_apps(query, apps)
    entry, options = names.decide(matches, same=_same_app)
    return entry, options, matches


def launch(entry: dict) -> str:
    """Start an index entry. Raises PermissionError for SteamVR."""
    if not entry.get("launchable", True) or is_steamvr(entry):
        raise PermissionError("SteamVR can't be launched by Connor - please start it yourself.")
    kind = entry["kind"]
    if kind == "steam":
        os.startfile(f"steam://rungameid/{entry['appid']}")
        return "via Steam"
    if kind == "shortcut" and entry.get("path") and Path(entry["path"]).exists():
        os.startfile(entry["path"])
        return "shortcut"
    if entry.get("aumid"):
        subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{entry['aumid']}"],
                         creationflags=CREATE_NO_WINDOW)
        return "app"
    if entry.get("target") and Path(entry["target"]).exists():
        os.startfile(entry["target"])
        return "exe"
    raise FileNotFoundError(f"no launch target for {entry['name']}")


# --------------------------------------------------------------------------- running apps
def running_groups() -> list[dict]:
    """Visible top-level windows grouped by process."""
    groups: dict[int, dict] = {}
    for w in _win.enum_windows():
        g = groups.get(w.pid)
        if g is None:
            path = _win.exe_path_of_pid(w.pid)
            g = groups[w.pid] = {"pid": w.pid, "exe": w.exe, "name": _win.friendly_exe_name(path or w.exe),
                                 "path": path, "windows": []}
        g["windows"].append(w)
    return list(groups.values())


def match_running(query: str, groups: list[dict]) -> list[tuple[float, dict]]:
    alias = ALIASES.get(_win.norm(query))
    # full exe paths of matching index entries (several browsers all run "chrome.exe")
    idx_targets: dict[str, float] = {}
    for s, a in match_apps(query, index.apps(), limit=3) if index._idx or CACHE_PATH.exists() else []:
        if s >= 0.85 and a.get("target"):
            t = os.path.normcase(a["target"])
            idx_targets[t] = max(idx_targets.get(t, 0), s)
    out = []
    for g in groups:
        stem = os.path.splitext(g["exe"])[0]
        s = max(names.name_score(query, stem), names.name_score(query, g["name"]))
        if alias:
            s = max(s, _win.fuzzy_score(alias, g["name"]), _win.fuzzy_score(alias, stem))
        if g.get("path") and os.path.normcase(g["path"]) in idx_targets:
            s = max(s, idx_targets[os.path.normcase(g["path"])] - 0.01)
        for w in g["windows"]:
            s = max(s, _win.fuzzy_score(query, w.title) - 0.05)
        out.append((s, g))
    out.sort(key=lambda x: -x[0])
    return [x for x in out if x[0] >= 0.6]


# --------------------------------------------------------------------------- tools
@tool(
    name="open_app",
    description=(
        "Launch an installed program, Microsoft Store app or Steam game by name (fuzzy: 'chrome', "
        "'spotify', 'discord', 'notepad', a game title). Tolerates speech-recognition mishearings "
        "(sound-alikes, spacing, numbers: 'note pad three' -> Notepad3); pass the name as heard. If it can't "
        "tell which app is meant it opens nothing and returns 'Did you mean ...' options - ask the user. "
        "If a matching app already has a window it is brought to the front instead. SteamVR cannot be "
        "launched with this tool - tell the user to start SteamVR themselves. Use open_url for websites "
        "and open_path for files/folders."
    ),
    params={"type": "object", "properties": {
        "name": {"type": "string", "description": "App or game name as the user said it."}},
        "required": ["name"]},
    category="pc",
)
async def open_app(ctx: ToolContext, name: str) -> ToolResult:
    if is_steamvr(name):
        return ToolResult.error("SteamVR can't be started by Connor. Ask the user to launch SteamVR themselves.")
    entry, options, matches = await ctx.run_sync(choose_app, name, index.apps())
    if entry is None and index.age() > 300 and (not matches or matches[0][0] < names.SURE):
        await ctx.run_sync(index.get, True)              # maybe it was installed since the last scan
        entry, options, matches = await ctx.run_sync(choose_app, name, index.apps())
    if entry is None and options:
        labels = [f"{a['name']} ({_kind_label(a)})" for a in options]
        return ToolResult.text(names.did_you_mean(labels, name, "app"))
    if entry is None:
        return ToolResult.error(f"No installed app matches '{name}'. Try search_apps with a different name, "
                                "or ask the user to spell it.")
    score = next(s for s, a in matches if a is entry)
    if not entry.get("launchable", True):
        return ToolResult.error(f"'{entry['name']}' can't be launched by Connor: {entry.get('blocked')}.")
    heard = "" if score >= names.SURE else f" (heard '{name}')"
    # already running? -> focus it
    tgt = os.path.normcase(entry.get("target") or "")
    if tgt.endswith(".exe") and not entry.get("args"):     # args may mean "open a specific profile/game"
        groups = await ctx.run_sync(running_groups)
        for g in groups:
            if g.get("path") and os.path.normcase(g["path"]) == tgt and g["windows"]:
                ok = await ctx.run_sync(_win.force_foreground, g["windows"][0].hwnd)
                if ok:
                    await ctx.run_sync(app_usage.record_launch, entry["name"])
                    return ToolResult.text(f"{entry['name']}{heard} was already running - brought it to the front.")
    how = await ctx.run_sync(launch, entry)
    await ctx.run_sync(app_usage.record_launch, entry["name"])
    alt = ""
    others = [a for s, a in matches if a is not entry and not _same_app(entry, a) and s > score - 0.03]
    if others:
        alt = f" (other close match: {others[0]['name']})"
    return ToolResult.text(f"Opening {entry['name']}{heard} ({how}){alt}.")


@tool(
    name="search_apps",
    description=("Search the installed-app index (Start Menu, Store apps, Steam games) without launching "
                 "anything. Returns the best matches with their type. Use to disambiguate before open_app, "
                 "or to answer 'do I have X installed'. Set refresh=true after the user installed something new."),
    params={"type": "object", "properties": {
        "query": {"type": "string"},
        "refresh": {"type": "boolean", "description": "Rebuild the index first (slow, ~5-15 s)."}},
        "required": ["query"]},
    category="pc",
)
async def search_apps(ctx: ToolContext, query: str, refresh: bool = False) -> ToolResult:
    if refresh:
        await ctx.run_sync(index.get, True)
    matches = await ctx.run_sync(match_apps, query, index.apps(), 8)
    if not matches:
        return ToolResult.text(f"No apps match '{query}'.")
    lines = []
    for s, a in matches:
        kind = {"steam": "Steam game", "uwp": "Store app", "shortcut": "app", "startapp": "app"}.get(a["kind"], a["kind"])
        extra = "" if a.get("launchable", True) else " - not launchable (SteamVR: user starts it)"
        lines.append(f"- {a['name']} ({kind}){extra}")
    return ToolResult.text("\n".join(lines))


@tool(
    name="list_running_apps",
    description=("List apps that currently have visible windows, grouped by process, with window titles. "
                 "Read-only. Use before close_app/focus_window when unsure what's open."),
    category="pc",
)
async def list_running_apps(ctx: ToolContext) -> ToolResult:
    groups = await ctx.run_sync(running_groups)
    if not groups:
        return ToolResult.text("No visible app windows.")
    lines = []
    for g in groups:
        titles = "; ".join(w.title[:60] for w in g["windows"][:4])
        more = f" (+{len(g['windows']) - 4} more)" if len(g["windows"]) > 4 else ""
        lines.append(f"- {g['name']} [{g['exe']}, pid {g['pid']}]: {titles}{more}")
    return ToolResult.text("\n".join(lines))


WM_CLOSE = 0x0010


def _post_close(hwnds: list[int]) -> None:
    for h in hwnds:
        _win.user32.PostMessageW(h, WM_CLOSE, 0, 0)


def _wait_exit(pids: list[int], timeout: float) -> list[int]:
    import psutil
    end = time.time() + timeout
    alive = list(pids)
    while alive and time.time() < end:
        time.sleep(0.25)
        alive = [p for p in alive if psutil.pid_exists(p) and _has_visible_window(p)]
    return alive


def _has_visible_window(pid: int) -> bool:
    return any(w.pid == pid for w in _win.enum_windows())


@tool(
    name="close_app",
    description=("Close an app's windows gracefully (like clicking X; the app may ask to save). May need "
                 "the user's confirmation. Matches by app name or window title. Does not force-kill - use "
                 "kill_process for hung apps. Returns which windows closed or are still open (e.g. waiting "
                 "on a save prompt)."),
    params={"type": "object", "properties": {
        "name": {"type": "string", "description": "App name or part of a window title."}},
        "required": ["name"]},
    category="pc",
)
async def close_app(ctx: ToolContext, name: str) -> ToolResult:
    groups = await ctx.run_sync(running_groups)
    matches = match_running(name, groups)
    if not matches:
        return ToolResult.error(f"No open app matches '{name}'.")
    best_score, top = matches[0]

    def same_program(g: dict) -> bool:
        if top.get("path") and g.get("path"):
            return os.path.normcase(g["path"]) == os.path.normcase(top["path"])
        return g["exe"].lower() == top["exe"].lower()
    chosen = [g for s, g in matches if s >= best_score - 0.02 and same_program(g)]
    wins = [w for g in chosen for w in g["windows"]]
    label = chosen[0]["name"]
    titles = "\n".join(f"  - {w.title[:90]}" for w in wins[:10])
    detail = (f"Close {label} ({chosen[0]['exe']}, PID {', '.join(str(g['pid']) for g in chosen)}) - "
              f"{len(wins)} window(s):\n{titles}\nThe app is asked to close normally; unsaved work may prompt or be lost.")
    if not await ctx.confirm(f"Close {label}?", detail, kind="close_app"):
        return ToolResult.text(f"Cancelled - {label} was left open.")
    await ctx.run_sync(_post_close, [w.hwnd for w in wins])
    alive = await ctx.run_sync(_wait_exit, [g["pid"] for g in chosen], 5.0)
    if alive:
        return ToolResult.text(f"Asked {label} to close; it still has a window open (maybe a save prompt).")
    return ToolResult.text(f"Closed {label}.")


# background refresh at import (core start); disabled under tests
if not os.environ.get("CONNOR_NO_BG_INDEX"):
    try:
        index.refresh_in_background()
    except Exception:
        log.exception("app index background refresh failed to start")
