"""settings.modules.hermes"""
from __future__ import annotations

import fnmatch
import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from ...config import advanced

PROFILE_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")

# Fixed values that were settings nobody changed (UX chunk 3c; a saved one is dropped by the settings
# migration, connor/modules/migrate.py step ux3c_agents):
NEW_SESSION_EVERY = "day"    # Hermes trims a session only when it gets very large, so a fresh one a day keeps requests cheap
IDLE_CLOSE_MINUTES = 30      # the connection stays up this long after a request
MAX_RESULT_CHARS = 4000      # characters of Hermes's reply the assistant gets to read
# The result of a request that outlasts the wait is always carried on, and a notice may always be read aloud

# Connor tools Hermes may call directly (connor_tool). Read-only ones run straight away; anything
# else the owner adds to the list is confirmed on every call.
READ_ONLY_TOOLS = frozenset({"weather", "world_time", "calculate", "convert_units", "now_playing",
                             "list_timers", "vr_status"})
# Never reachable from Hermes, whatever the list says: a shell, typing into the PC, Connor's own
# agents and anything that adds more tools.
FORBIDDEN_TOOLS = ("*shell*", "type_text", "press_keys", "hermes_*", "coding_*", "module_*", "mcp_*")


def forbidden(name: str) -> bool:
    return any(fnmatch.fnmatchcase(name, p) for p in FORBIDDEN_TOOLS)


class HermesSettings(BaseModel):
    home: str = advanced("", group="Hermes", title="Hermes folder",
                         description="Where Hermes is installed. Empty: the usual place in your local app data.")
    profile: str = advanced("", group="Hermes", title="Hermes profile",
                            description="The Hermes profile Connor uses, with its own settings, memory and skills. Empty: Hermes's default profile, which every Hermes install has.")
    # Off: the session's toolset has no terminal, no code execution and no browser (its main tool
    # runs code). On: a misheard request or a page's hidden instruction could run commands as the
    # user, and Connor can't ask first: Hermes's own approvals decide, never the client. See service.py.
    allow_terminal: bool = Field(False, title="Terminal and code",
                                 description="Let Hermes run shell commands and code when Connor asks it")
    # Only counts with allow_terminal on. browser_exec runs model-written Python on the PC with no
    # sandbox, and Hermes offers it only to a session that has the `terminal` tool, so a browser
    # without a shell doesn't exist. Honouring this alone would leave the shell open with the
    # setting above off. See service.py.
    allow_browser: bool = Field(False, title="Browser",
                                description="Let Hermes drive a real browser when Connor asks it")
    # "ask": every request needs your OK; "allow_reads": reading and searching run directly;
    # "allow_all": every request is allowed automatically. The one control for Hermes's requests:
    # there is no Confirmations row for Hermes. Hermes's own calls to Connor that change something (a
    # reminder, a tool, a request) follow this select too (allow_all = no question); only the model
    # switch always asks. How long a question waits: the Ask wait of the General tab
    # (confirm.ask_timeout_s). Separate from the coding agent's setting.
    permission_policy: Literal["ask", "allow_reads", "allow_all"] = Field("allow_all", title="Permissions")
    # A value from the session's list (provider:model). Empty: never touch the session's model.
    default_model: str = Field("", title="Default model",
                               description="The model Hermes uses for Connor's requests, until you change it. Empty: Hermes's own setting.")
    wait_seconds: int = advanced(20, group="Hermes", title="Wait for an answer", ge=0, le=120,
                                 description="Seconds Connor waits before saying Hermes is still on it and reporting later")
    save_folder: str = Field("", title="Save files to",
                             description="Where Hermes puts screenshots and files it makes, unless you name another place. Empty: a folder in Connor's data.")
    notes: list[str] = Field(default_factory=list, title="Notes for Hermes",
                             description="Standing instructions, one per line. Sent at the start of each Hermes session, so you never repeat them.")
    time_limit_minutes: int = Field(60, ge=5, le=600, title="Time limit",
                                    description="A request is cancelled after running this many minutes")
    bridge_tools: list[str] = Field(default_factory=lambda: sorted(READ_ONLY_TOOLS), title="Tools Hermes may use",
                                    description="Connor tools Hermes can call, one per line. Ones that change something ask you each time.")

    @field_validator("bridge_tools")
    @classmethod
    def _bridge(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for n in v or []:
            n = str(n).strip()
            if n and n not in out and not forbidden(n):
                out.append(n)
        return out[:40]

    @field_validator("notes")
    @classmethod
    def _notes(cls, v: list[str]) -> list[str]:
        return [n for n in (str(x).strip()[:500] for x in v or []) if n][:20]

    @field_validator("home", "save_folder", "default_model")
    @classmethod
    def _home(cls, v: str) -> str:
        return str(v or "").strip().strip('"')

    @field_validator("profile")
    @classmethod
    def _profile(cls, v: str) -> str:
        """It becomes a path and an argument, so only Hermes's own name format gets through."""
        v = str(v or "").strip().lower()
        if v == "default":
            return ""
        if v and not PROFILE_RE.fullmatch(v):
            raise ValueError("profile: lower-case letters, digits, - and _ (as Hermes names profiles)")
        return v
