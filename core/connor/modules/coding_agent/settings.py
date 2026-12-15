"""settings.modules.coding_agent"""
from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from ...config import advanced

NAME_RE = re.compile(r"^[\w][\w .+-]{0,39}$")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
SECRET_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
SECRET_PREFIX = "secret:"

# Fixed values that were settings nobody changed (UX chunk 3c; a saved one is dropped by the settings
# migration, connor/modules/migrate.py step ux3c_agents):
IDLE_CLOSE_MINUTES = 30      # a finished task's agent stays up this long for follow-ups
# Plan steps aren't spoken as they start: only the start, questions and the end are.


def _name(v: str, what: str) -> str:
    v = re.sub(r"\s+", " ", str(v or "")).strip()
    if not NAME_RE.match(v):
        raise ValueError(f"{what} name: 1-40 letters, digits, spaces and . + - _")
    return v


class Agent(BaseModel):
    """An ACP coding agent: the program Connor starts (stdio) and its arguments."""
    name: str
    command: str                                   # the agent program (an .exe, node, python ...; never a .ps1)
    args: list[str] = Field(default_factory=list)  # e.g. the agent's ACP subcommand
    env: dict[str, str] = Field(default_factory=dict)   # "secret:<name>" values come from the keyring
    enabled: bool = True
    # Default session options, applied to every new session (option values as the agent reports them;
    # empty = the agent's own default). See options.py.
    model: str = Field("", max_length=200)
    effort: str = Field("", max_length=60)

    @field_validator("name")
    @classmethod
    def _n(cls, v: str) -> str:
        return _name(v, "agent")

    @field_validator("command")
    @classmethod
    def _cmd(cls, v: str) -> str:
        v = str(v or "").strip().strip('"')
        if not v:
            raise ValueError("an agent needs a command (the program to start)")
        if v.lower().endswith(".ps1"):
            raise ValueError("PowerShell scripts can't be launched; point to the program itself")
        return v

    @field_validator("args")
    @classmethod
    def _args(cls, v: list[str]) -> list[str]:
        v = [str(a) for a in (v or [])]
        if len(v) > 32 or any(len(a) > 2048 or "\x00" in a for a in v):
            raise ValueError("args: at most 32 arguments of up to 2048 characters")
        return v

    @field_validator("env")
    @classmethod
    def _env(cls, v: dict[str, str]) -> dict[str, str]:
        out = {}
        for k, val in (v or {}).items():
            k, val = str(k).strip(), str(val)
            if not ENV_KEY_RE.match(k):
                raise ValueError(f"env: {k!r} is not a valid variable name")
            if val.startswith(SECRET_PREFIX) and not SECRET_RE.match(val[len(SECRET_PREFIX):].strip()):
                raise ValueError(f"env {k}: secret names are letters, digits and _ (secret:<name>)")
            out[k] = val.strip() if val.startswith(SECRET_PREFIX) else val
        return out

    def secret_refs(self) -> dict[str, str]:
        return {k: v[len(SECRET_PREFIX):] for k, v in self.env.items() if v.startswith(SECRET_PREFIX)}


class Project(BaseModel):
    """A folder the agent may work in (its session's working directory)."""
    name: str
    path: str

    @field_validator("name")
    @classmethod
    def _n(cls, v: str) -> str:
        return _name(v, "project")

    @field_validator("path")
    @classmethod
    def _p(cls, v: str) -> str:
        v = str(v or "").strip().strip('"')
        if not re.match(r"^([A-Za-z]:[\\/]|\\\\|/)", v):
            raise ValueError("project path: an absolute folder path")
        return v.rstrip("\\/") if len(v) > 3 else v


class CodingAgentSettings(BaseModel):
    agents: list[Agent] = Field(default_factory=list)
    default_agent: str = Field("", title="Default agent", description="Used for new tasks (empty: the first enabled one)")
    projects: list[Project] = Field(default_factory=list)
    default_project: str = Field("", title="Default project", description="Used when a task names no project")
    # "ask": every permission request needs your OK; "allow_reads": reading / searching / fetching
    # run directly, edits, commands, deletes and moves still ask; "allow_all": every request is
    # allowed automatically (each one is still listed on the task card). The one control for the
    # agent's requests: there is no Confirmations row for the coding agent. Starting a task follows
    # this select too (allow_all = no question); only deleting a session always asks. How long a
    # question waits: the Ask wait of the General tab (confirm.ask_timeout_s).
    permission_policy: Literal["ask", "allow_reads", "allow_all"] = Field("allow_all", title="Permissions")
    max_session_minutes: int = Field(60, ge=5, le=600, title="Time limit",
                                     description="A task, or a follow-up to it, is cancelled after running this many minutes")

    @model_validator(mode="after")
    def _unique(self) -> "CodingAgentSettings":
        for what, names in (("agent", [a.name.casefold() for a in self.agents]),
                            ("project", [p.name.casefold() for p in self.projects])):
            dup = {n for n in names if names.count(n) > 1}
            if dup:
                raise ValueError(f"duplicate {what} names: {sorted(dup)}")
        return self
