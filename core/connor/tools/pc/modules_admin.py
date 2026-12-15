"""Managing modules from a conversation: list, install / remove user modules (always confirmed),
have the coding agent write a new one, check a module folder."""
from __future__ import annotations

from pathlib import Path

from ..base import ToolContext, ToolResult, tool


def _mm(ctx: ToolContext):
    return getattr(ctx.core, "modules", None)


NO_MANAGER = ToolResult.error("Modules aren't available in this Connor.")


@tool(name="module_list",
      description="The installed modules (built-in and user modules): on/off, running, version, what they do.",
      category="pc")
async def module_list(ctx: ToolContext) -> ToolResult:
    mm = _mm(ctx)
    if mm is None:
        return NO_MANAGER
    lines = []
    for m in mm.list():
        kind = "built-in" if m.get("builtin") else ("user, made by the coding agent" if m.get("created_by") == "coding_agent" else "user")
        state = "broken" if m.get("broken") else ("on" if m.get("running") else ("enabled, not running" if m.get("enabled") else "off"))
        lines.append(f"- {m.get('name')} ({m['id']}, {kind}, v{m.get('version') or '?'}): {state}. {(m.get('description') or '')[:140]}")
    return ToolResult.text("\n".join(lines) or "No modules.")


@tool(name="module_install",
      description=("Install a user module from a folder or a .zip (a Connor module package with module.json). The user "
                   "sees the manifest, the requested keys and Python packages and must confirm; the module is checked "
                   "first and turned on afterwards, without restarting Connor."),
      params={"type": "object", "properties": {"path": {"type": "string", "description": "Folder or .zip path"}},
              "required": ["path"]},
      category="pc")
async def module_install(ctx: ToolContext, path: str) -> ToolResult:
    mm = _mm(ctx)
    if mm is None:
        return NO_MANAGER
    r = await mm.install(path, enable=True, confirm=True)
    if r.get("ok"):
        return ToolResult.text(f"Installed and turned on: {r['module'].get('name')} ({r['id']}).")
    if r.get("declined"):
        return ToolResult.text("Not installed - the user said no.")
    from ...modules.check import format_report
    detail = ("\n" + format_report(r["report"])) if r.get("report") else ""
    return ToolResult.error(f"Not installed: {r.get('error')}{detail}")


@tool(name="module_uninstall",
      description="Remove a user module (asks the user first; the folder goes to the trash, its settings are kept).",
      params={"type": "object", "properties": {"id": {"type": "string", "description": "The module id"}},
              "required": ["id"]},
      category="pc")
async def module_uninstall(ctx: ToolContext, id: str) -> ToolResult:  # noqa: A002
    mm = _mm(ctx)
    if mm is None:
        return NO_MANAGER
    r = await mm.uninstall(str(id), confirm=True)
    if r.get("ok"):
        return ToolResult.text(f"Removed the module {id}.")
    return ToolResult.text("Not removed - the user said no.") if r.get("declined") else ToolResult.error(r["error"])


@tool(name="module_create",
      description=("Have the coding agent write a new Connor module (a new feature or tool for Connor) from a description. "
                   "Use for 'make a module that ...', 'add a feature to Connor that ...'. Runs as a coding task in "
                   "Connor's module workspace; when it finishes, Connor checks the module and asks the user whether to "
                   "install it. Returns right away - don't claim the module exists before that."),
      params={"type": "object", "properties": {
          "description": {"type": "string", "description": "What the module should do, complete and specific"},
          "id": {"type": "string", "description": "Optional module id (a-z, 0-9, _)"}}, "required": ["description"]},
      category="pc")
async def module_create(ctx: ToolContext, description: str, id: str | None = None) -> ToolResult:  # noqa: A002
    mm = _mm(ctx)
    if mm is None:
        return NO_MANAGER
    r = await mm.create(description, id or None)
    if r.get("ok"):
        return ToolResult.text(r["message"])
    return ToolResult.text("Not started - the user said no.") if r.get("declined") else ToolResult.error(r["error"])


@tool(name="module_check",
      description=("Check a module: an installed user module's id, a module being written in the module workspace "
                   "(its id), or a folder path. Returns PASS/FAIL with the reasons (e.g. to pass on to the coding agent)."),
      params={"type": "object", "properties": {"target": {"type": "string", "description": "Module id or folder path"}},
              "required": ["target"]},
      category="pc")
async def module_check(ctx: ToolContext, target: str) -> ToolResult:
    from ... import paths
    from ...modules.check import format_report, run_check
    mm = _mm(ctx)
    t = str(target or "").strip()
    folder = None
    if mm is not None and mm.is_user(t):
        folder = Path(mm.entries[t].module.package["path"])
    elif (paths.MODULES_DEV / t).is_dir():
        folder = paths.MODULES_DEV / t
    elif Path(t).is_dir():
        folder = Path(t)
    if folder is None:
        return ToolResult.error(f"No module folder for '{t}'.")
    return ToolResult.text(format_report(await run_check(folder)))
