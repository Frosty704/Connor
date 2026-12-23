"""run_powershell: confirm-gated arbitrary PowerShell for anything the curated
tools can't do. Disabled entirely when settings.pc.allow_shell is false."""
from __future__ import annotations

import base64
import logging
import subprocess

from ..base import ToolContext, ToolResult, tool
from .apps import is_steamvr

log = logging.getLogger(__name__)

TIMEOUT_S = 60
MAX_OUT = 4000
CREATE_NO_WINDOW = 0x08000000
# UTF-8 output plumbing, prepended invisibly; the user's command runs unchanged.
_PRELUDE = "$OutputEncoding = [Console]::OutputEncoding = [Text.Encoding]::UTF8; $ProgressPreference = 'SilentlyContinue'\n"


def build_argv(command: str) -> list[str]:
    # -EncodedCommand (base64 UTF-16LE) is -Command without command-line quoting pitfalls.
    enc = base64.b64encode((_PRELUDE + command).encode("utf-16-le")).decode("ascii")
    return ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", enc]


def _trunc(s: str, n: int) -> str:
    s = s.strip()
    return s if len(s) <= n else s[: n // 2] + f"\n…[{len(s) - n} chars cut]…\n" + s[-n // 2:]


def run(command: str, timeout: float = TIMEOUT_S) -> dict:
    p = subprocess.Popen(build_argv(command), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         stdin=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW)
    try:
        out, err = p.communicate(timeout=timeout)
        timed_out = False
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            import psutil
            for c in psutil.Process(p.pid).children(recursive=True):
                c.kill()
        except Exception:
            pass
        p.kill()
        out, err = p.communicate()
    return {"code": p.returncode, "timed_out": timed_out,
            "stdout": out.decode("utf-8", errors="replace"), "stderr": err.decode("utf-8", errors="replace")}


def _enabled(core) -> bool:
    return bool(core.settings.s.pc.allow_shell)


@tool(
    name="run_powershell",
    description=("Run a PowerShell command on the user's PC (Windows PowerShell 5.1, no profile, 60 s timeout) "
                 "when no dedicated tool can do the job - e.g. querying system info, changing a setting, file "
                 "operations. The user may have to approve the exact command first, so keep it short, readable and "
                 "non-interactive. Returns exit code, stdout and stderr (truncated to ~4000 chars). Prefer read-only "
                 "commands; never use it to start SteamVR."),
    params={"type": "object", "properties": {
        "command": {"type": "string", "description": "The PowerShell script text to run."},
        "reason": {"type": "string", "description": "One line, shown to the user: why this is needed."}},
        "required": ["command", "reason"]},
    category="pc",
    smart=True,
    enabled=_enabled,
)
async def run_powershell(ctx: ToolContext, command: str, reason: str = "") -> ToolResult:
    if not ctx.settings.pc.allow_shell:
        return ToolResult.error("PowerShell is turned off (General tab, Confirmations: PC commands is Off).")
    if not command or not command.strip():
        return ToolResult.error("Empty command.")
    if is_steamvr(command) and any(k in command.lower() for k in ("start", "run", "invoke", "steam://", ".exe", "&")):
        return ToolResult.error("Refused: starting SteamVR is left to the user.")
    detail = (f"Reason: {reason.strip() or '(none given)'}\n\nPowerShell command:\n{command}")
    if not await ctx.confirm("Run PowerShell command?", detail, kind="shell"):
        return ToolResult.text("Cancelled - the command was not run.")
    r = await ctx.run_sync(run, command)
    parts = [f"Exit code {r['code']}" + (" (TIMED OUT after 60 s, killed)" if r["timed_out"] else "")]
    if r["stdout"].strip():
        parts.append("stdout:\n" + _trunc(r["stdout"], MAX_OUT))
    if r["stderr"].strip():
        parts.append("stderr:\n" + _trunc(r["stderr"], MAX_OUT // 2))
    if len(parts) == 1:
        parts.append("(no output)")
    text = "\n".join(parts)
    res = ToolResult.error(text) if r["timed_out"] else ToolResult.text(text)
    res.failed = r["timed_out"] or r["code"] != 0
    return res
