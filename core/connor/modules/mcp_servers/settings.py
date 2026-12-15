"""settings.modules.mcp_servers"""
from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_]{0,23}$")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
SECRET_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
SECRET_PREFIX = "secret:"


class MCPServer(BaseModel):
    # short id: tool names become mcp_<name>_<tool>; the auth token is keyring "mcp_<name>_token"
    name: str
    # "http" = streamable HTTP (current MCP spec), "sse" = legacy HTTP+SSE, "auto" = try to detect,
    # "stdio" = Connor starts `command` and talks to it over stdin/stdout
    transport: Literal["http", "sse", "auto", "stdio"] = "http"
    url: str = ""                                      # http(s) URL (the only place Connor connects)
    # stdio: the program (node, python, an .exe; npm/npx .cmd shims are unwrapped, .ps1 refused),
    # its arguments, extra environment variables (a value "secret:<name>" is read from the
    # keyring at launch and never written anywhere) and its working folder ("" = data/mcp/<name>)
    command: str = ""
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str = ""
    enabled: bool = True
    # which calls need the user's OK: every call / only tools not marked read-only / never (Don't
    # ask: the server's tools run without asking; the default for a new server). This is the only
    # confirmation control of an MCP server, and the foobar2000 playlist questions follow it.
    # An install that saved nothing here keeps the older default "all" (migration step
    # "confirmations_one_place" writes it down).
    confirm: Literal["all", "non_readonly", "never"] = "never"
    auth_header: str = "Authorization"                 # header that carries the token (if one is set)
    auth_scheme: str = "Bearer"                        # prefix before the token ("" = send it as-is)
    max_tools: int = Field(100, ge=1, le=200)          # tools offered to the model from this server (deferred-loaded)
    max_result_chars: int = Field(20000, ge=500, le=200000)
    # an integration (connor/modules/mcp_servers/integrations/<id>/) replaces this server's raw
    # mcp_<name>_* tools with curated ones; its own settings live in integration_settings
    integration: str = ""
    # The user's notes for Connor about this server's tools (added to the system prompt while
    # the server is connected), e.g. which arguments a task needs that the tool schema doesn't say
    notes: str = Field("", max_length=2000)
    # One line saying what the server covers, for Connor's directory of connected servers
    # (empty: written automatically from the server's own description and tools)
    summary: str = Field("", max_length=300)
    integration_settings: dict[str, Any] = Field(default_factory=dict)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = str(v or "").strip().lower()
        if not NAME_RE.match(v):
            raise ValueError("name: 1-24 characters a-z, 0-9 and _, starting with a letter or digit")
        return v

    @field_validator("url", "command", "cwd", "integration")
    @classmethod
    def _strip(cls, v: str) -> str:
        return str(v or "").strip()

    @field_validator("auth_header")
    @classmethod
    def _header(cls, v: str) -> str:
        v = str(v or "").strip() or "Authorization"
        if not re.match(r"^[A-Za-z0-9-]{1,64}$", v):
            raise ValueError("auth_header must be a plain HTTP header name")
        return v

    @field_validator("args")
    @classmethod
    def _args(cls, v: list[str]) -> list[str]:
        v = [str(a) for a in (v or [])]
        if len(v) > 64 or any(len(a) > 4096 or "\x00" in a for a in v):
            raise ValueError("args: at most 64 arguments of up to 4096 characters")
        return v

    @field_validator("env")
    @classmethod
    def _env(cls, v: dict[str, str]) -> dict[str, str]:
        out: dict[str, str] = {}
        for k, val in (v or {}).items():
            k, val = str(k).strip(), str(val)
            if not ENV_KEY_RE.match(k):
                raise ValueError(f"env: {k!r} is not a valid variable name")
            if val.startswith(SECRET_PREFIX) and not SECRET_RE.match(val[len(SECRET_PREFIX):].strip()):
                raise ValueError(f"env {k}: secret names are letters, digits and _ (secret:<name>)")
            if "\x00" in val or len(val) > 8192:
                raise ValueError(f"env {k}: value too long")
            out[k] = val.strip() if val.startswith(SECRET_PREFIX) else val
        if len(out) > 64:
            raise ValueError("env: at most 64 variables")
        return out

    @model_validator(mode="after")
    def _transport(self) -> "MCPServer":
        if self.transport == "stdio":
            if not self.command:
                raise ValueError("a stdio server needs a command (the program to start)")
            if self.command.lower().endswith(".ps1"):
                raise ValueError("PowerShell scripts can't be launched; use node, python or an .exe")
        elif not re.match(r"^https?://[^\s/]+", self.url, re.I):
            raise ValueError("url must start with http:// or https://")
        if self.integration:
            from .integrations import get as get_integration
            integ = get_integration(self.integration)
            if integ is not None and integ.settings_model is not None:
                self.integration_settings = integ.settings_model.model_validate(
                    self.integration_settings or {}).model_dump()
        return self

    def secret_refs(self) -> dict[str, str]:
        """env var -> keyring secret name, for values written as "secret:<name>"."""
        return {k: v[len(SECRET_PREFIX):] for k, v in self.env.items() if v.startswith(SECRET_PREFIX)}

    def connection_key(self) -> dict:
        """Everything that needs a new connection when it changes (integration_settings doesn't)."""
        return self.model_dump(exclude={"integration_settings", "notes", "summary"})


class MCPServersSettings(BaseModel):
    servers: list[MCPServer] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique(self) -> "MCPServersSettings":
        names = [s.name for s in self.servers]
        dup = {n for n in names if names.count(n) > 1}
        if dup:
            raise ValueError(f"duplicate MCP server names: {sorted(dup)}")
        return self


def token_secret(name: str) -> str:
    return f"mcp_{name}_token"
