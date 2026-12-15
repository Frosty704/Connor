"""The module workspace (Connor/modules-dev/) and creating modules with the coding agent.

    ensure_workspace()   -> Connor/modules-dev/ with AGENTS.md (regenerated) and template/focus_timer/
    agents_md()          -> the brief for writing a user module: the "User modules" part of
                            docs/modules.md + a public-API reference generated from the code
    new_module_dir(...)  -> modules-dev/<id>/, a renamed copy of the template
    create_with_agent()  -> coding task in modules-dev/ ("write module <id> that ...", must pass
                            scripts/check_module.py); when it ends, Connor checks it again itself and
                            offers to install it (the install confirmation) - never without a yes.
"""
from __future__ import annotations

import dataclasses
import importlib
import inspect
import logging
import re
import shutil
import sys
from pathlib import Path

from .. import paths
from . import package as pkg

log = logging.getLogger(__name__)

TEMPLATE = Path(__file__).resolve().parent / "_template" / "focus_timer"
TEMPLATE_ID, TEMPLATE_NAME, TEMPLATE_CLASS = "focus_timer", "Focus timer", "FocusTimer"
DOCS = paths.ROOT / "docs" / "modules.md"
BEGIN, END = "<!-- agents:begin -->", "<!-- agents:end -->"
CHECK_SCRIPT = paths.ROOT / "scripts" / "check_module.py"
WORKSPACE_NAME = "Connor modules"


# --------------------------------------------------------------------------- AGENTS.md
def _first_line(obj) -> str:
    """The docstring's first paragraph, on one line."""
    doc = (inspect.getdoc(obj) or "").strip()
    para = re.split(r"\n\s*\n", doc, maxsplit=1)[0] if doc else ""
    para = re.sub(r"\s+", " ", para)
    return para if len(para) <= 240 else para[:237].rsplit(" ", 1)[0] + "..."


def _sig(fn, drop_self: bool = True) -> str:
    try:
        s = inspect.signature(fn)
    except (TypeError, ValueError):
        return "(...)"
    params = list(s.parameters.values())
    if drop_self and params and params[0].name in ("self", "cls"):
        params = params[1:]
    return str(s.replace(parameters=params))


def _class_ref(name: str, cls) -> list[str]:
    out = [f"- **class `{name}`** - {_first_line(cls)}"]
    if dataclasses.is_dataclass(cls):
        for f in dataclasses.fields(cls):
            if f.name.startswith("_"):
                continue
            default = "" if f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING else \
                f" = {f.default!r}" if f.default is not dataclasses.MISSING else " = (empty)"
            out.append(f"  - `{f.name}: {getattr(f.type, '__name__', f.type)}{default}`")
    else:
        ann = {}
        for klass in reversed(cls.__mro__):
            ann.update(getattr(klass, "__annotations__", {}))
        for attr, typ in ann.items():
            if attr.startswith("_") or attr == "package":
                continue
            val = getattr(cls, attr, None)
            out.append(f"  - attribute `{attr}` (default `{val!r}`)")
    for attr, val in sorted(vars(cls).items()):
        if attr.startswith("_"):
            continue
        if isinstance(val, property):
            out.append(f"  - property `{attr}` - {_first_line(val)}")
        elif isinstance(val, (classmethod, staticmethod)):
            fn = val.__func__
            out.append(f"  - `{name}.{attr}{_sig(fn, isinstance(val, classmethod))}` - {_first_line(fn)}")
        elif inspect.isfunction(val):
            kind = "async " if inspect.iscoroutinefunction(val) else ""
            out.append(f"  - `{kind}{attr}{_sig(val)}` - {_first_line(val)}")
    return out


def api_reference() -> str:
    """Signatures of every public API symbol (PUBLIC_API), from the code itself."""
    lines = ["## Public API reference (generated)", "",
             "Module code may import these and nothing else from Connor:", ""]
    for modname, names in pkg.PUBLIC_API.items():
        mod = importlib.import_module(modname)
        lines.append(f"### `{modname}`" + (" (tests only)" if modname in pkg.TEST_ONLY else ""))
        lines.append("")
        for n in names:
            obj = getattr(mod, n)
            if inspect.isclass(obj):
                lines += _class_ref(n, obj)
            elif callable(obj):
                kind = "async " if inspect.iscoroutinefunction(obj) else ""
                lines.append(f"- `{kind}{n}{_sig(obj, False)}` - {_first_line(obj)}")
            else:
                lines.append(f"- `{n}`")
        lines.append("")
    return "\n".join(lines)


def docs_section() -> str:
    try:
        text = DOCS.read_text(encoding="utf-8")
    except OSError:
        return "(docs/modules.md is missing)"
    a, b = text.find(BEGIN), text.find(END)
    return text[a + len(BEGIN):b].strip() if a >= 0 and b > a else "(the user-module guide wasn't found in docs/modules.md)"


def agents_md() -> str:
    py, check = sys.executable, CHECK_SCRIPT
    return "\n".join([
        "# Writing a Connor module",
        "",
        "This folder is Connor's module workspace. Each subfolder is one module being written; "
        "`template/focus_timer/` is a complete, working example to copy from. Installed modules live in "
        f"`{paths.USER_MODULES}` - never write there; Connor installs a module after the user approves it.",
        "",
        f"**Done = the check passes:** `\"{py}\" \"{check}\" <module folder>` prints PASS.",
        "",
        docs_section(),
        "",
        api_reference(),
    ])


def ensure_workspace(root: Path | None = None) -> Path:
    """Create / refresh Connor/modules-dev/: AGENTS.md (regenerated) and template/focus_timer/."""
    ws = Path(root) if root is not None else paths.MODULES_DEV
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "AGENTS.md").write_text(agents_md(), encoding="utf-8")
    tpl = ws / "template" / TEMPLATE_ID
    if tpl.exists():
        shutil.rmtree(tpl)
    shutil.copytree(TEMPLATE, tpl, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
    return ws


# --------------------------------------------------------------------------- a new module folder
def slug_id(text: str) -> str:
    words = re.findall(r"[a-z0-9]+", str(text or "").lower())
    stop = {"a", "an", "the", "that", "which", "to", "for", "of", "my", "me", "and", "module", "with", "in", "on"}
    keep = [w for w in words if w not in stop][:3] or ["my", "module"]
    s = "_".join(keep)
    if not s[0].isalpha():
        s = "m_" + s
    return s[:32].rstrip("_")


def free_id(base: str, taken: set[str], ws: Path) -> str:
    mid, n = base, 2
    while mid in taken or (ws / mid).exists():
        suffix = f"_{n}"
        mid = base[:32 - len(suffix)] + suffix
        n += 1
    return mid


def new_module_dir(ws: Path, module_id: str, name: str, description: str) -> Path:
    """modules-dev/<id>/: the template renamed (id, name, class name, description)."""
    dest = Path(ws) / module_id
    if dest.exists():
        raise pkg.PackageError(f"modules-dev/{module_id} already exists")
    shutil.copytree(TEMPLATE, dest, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))
    cls = "".join(p.capitalize() for p in module_id.split("_"))
    for f in dest.rglob("*"):
        if f.is_file() and f.suffix in (".py", ".js", ".json", ".md"):
            s = f.read_text(encoding="utf-8")
            s = s.replace(TEMPLATE_ID, module_id).replace(TEMPLATE_NAME, name).replace(TEMPLATE_CLASS, cls)
            f.write_text(s, encoding="utf-8")
    import json
    man = json.loads((dest / pkg.MANIFEST).read_text(encoding="utf-8"))
    man.update(name=name, description=description[:300], created_by="coding_agent", version="0.1")
    (dest / pkg.MANIFEST).write_text(json.dumps(man, indent=2), encoding="utf-8")
    return dest


PROMPT = """Build a new Connor module in the folder `{mid}/` of this workspace.

What it should do: {description}

Read AGENTS.md in this workspace first - it is the complete guide (package format, the public API, the rules).
`{mid}/` already holds a copy of the template module, renamed to `{mid}`: replace its example code with the real
feature. Keep the id "{mid}" in module.json; update name, description and version.

Rules: import only the public Connor API listed in AGENTS.md, the standard library and the packages you declare in
module.json requires.python. Keep spoken text free of paths, commands and IDs. Write tests in `{mid}/tests/` with
connor.modules.testing.harness. Work only inside this workspace.

When you think it is done, run:
  "{python}" "{check}" {mid}
and fix every error until it prints PASS. Do not install the module - Connor installs it after the user approves.
Finish with two or three sentences: what the module does and which tools it adds."""


def agent_ready(core) -> dict:
    svc = core.services.get("coding_agent") if core is not None else None
    if svc is None:
        return {"ok": False, "why": "Turn on the Coding agent module first."}
    try:
        if svc.agent_cfg() is None:
            return {"ok": False, "why": "Add a coding agent in the Coding agent module first."}
    except Exception:
        return {"ok": False, "why": "The coding agent isn't ready."}
    return {"ok": True, "why": ""}


async def create_with_agent(manager, description: str, module_id: str | None = None) -> dict:
    description = re.sub(r"\s+", " ", str(description or "")).strip()
    if not description:
        return {"ok": False, "error": "Describe what the module should do."}
    ready = agent_ready(manager.core)
    if not ready["ok"]:
        return {"ok": False, "error": ready["why"]}
    from . import discover
    taken = set(discover()) | set(manager.entries) | {d.name for d in pkg.user_dirs(manager.user_root)}
    ws = ensure_workspace()
    if module_id:
        if not pkg.ID_RE.match(module_id):
            return {"ok": False, "error": "id: 2-32 characters a-z, 0-9 and _, starting with a letter"}
        if module_id in taken:
            return {"ok": False, "error": f"the id '{module_id}' is already used"}
        mid = module_id if not (ws / module_id).exists() else free_id(module_id, taken, ws)
    else:
        mid = free_id(slug_id(description), taken, ws)
    name = " ".join(w.capitalize() if i == 0 else w for i, w in enumerate(mid.replace("_", " ").split()))
    folder = new_module_dir(ws, mid, name, description)
    prompt = PROMPT.format(mid=mid, description=description, python=sys.executable, check=CHECK_SCRIPT)
    svc = manager.core.services["coding_agent"]

    async def finished(task) -> None:
        await _offer_install(manager, mid, folder)

    r = await svc.start_task(prompt, workspace={"name": WORKSPACE_NAME, "path": str(ws)},
                             title=f"New module {mid}: {description}", on_done=finished)
    if not r.get("ok"):
        shutil.rmtree(folder, ignore_errors=True)
        return {"ok": False, "error": r.get("message") or "the coding task didn't start", **{k: r[k] for k in ("declined",) if k in r}}
    manager.last_create = {"id": mid, "folder": str(folder), "report": None}
    return {"ok": True, "id": mid, "folder": str(folder), "message": (
        f"The coding agent is writing the module '{mid}'. When it finishes, Connor checks it and asks "
        "whether to install it.")}


async def _offer_install(manager, mid: str, folder: Path) -> None:
    from .check import format_report, run_check
    hub = manager.hub
    report = await run_check(folder)
    manager.last_create = {"id": mid, "folder": str(folder), "report": report}
    if not report.get("ok"):
        await hub.notify("The new module didn't pass its check", format_report(report)[:900], level="warn")
        await _say(manager, "The new module didn't pass its check. I can ask the coding agent to fix it.")
        return
    await _say(manager, "The new module passed its check.")
    r = await manager.install(str(folder), enable=True, confirm=True, created_by="coding_agent")
    if r.get("ok"):
        await hub.notify("Module installed", f"{r['module'].get('name', mid)} is on.")
        await _say(manager, f"The module {r['module'].get('name', mid)} is installed and on.")
    elif not r.get("declined"):
        await hub.notify("The new module wasn't installed", r.get("error", "")[:400], level="warn")


async def _say(manager, text: str) -> None:
    voice = manager.core.services.get("voice")
    try:
        if voice is not None and manager.core.settings.s.tts.enabled:
            await voice.say(text)
    except Exception:
        log.debug("speaking failed", exc_info=True)
