"""MCP server integrations: curated support for a specific MCP server.

A server entry in settings.modules.mcp_servers.servers can carry `integration: "<id>"` (+ its
`integration_settings`). Each package `integrations/<id>/` with an `integration.py` exporting
`INTEGRATION` (an `Integration`, see base.py) is one. While its server is enabled (or, with
`needs_connection`, connected) the mcp_servers service attaches it: its curated tools, prompt
text, vocabulary, card kinds / VR pop-ups, hub commands, services and status are registered
through an IntegrationContext and all removed again when it detaches (server off or removed,
module off, Connor exits). The server's raw mcp_<name>_* passthrough tools are not offered while
an integration is attached. Guide: docs/modules.md ("Integrations").
"""
from __future__ import annotations

import importlib
import logging
import pkgutil

from .base import Integration, IntegrationContext, ToolSet  # noqa: F401

log = logging.getLogger(__name__)

_found: dict[str, Integration] | None = None
errors: dict[str, str] = {}


def discover(refresh: bool = False) -> dict[str, Integration]:
    global _found
    if _found is not None and not refresh:
        return _found
    out: dict[str, Integration] = {}
    for info in pkgutil.iter_modules(__path__):
        if not info.ispkg or info.name.startswith("_"):
            continue
        try:
            mod = importlib.import_module(f"{__name__}.{info.name}.integration")
            integ = getattr(mod, "INTEGRATION")
            if isinstance(integ, type):
                integ = integ()
            if not isinstance(integ, Integration):
                raise TypeError("INTEGRATION is not an Integration")
            if integ.id != info.name:
                raise ValueError(f"INTEGRATION.id {integ.id!r} must equal the package name {info.name!r}")
            out[integ.id] = integ
            errors.pop(info.name, None)
        except Exception as e:
            errors[info.name] = f"{type(e).__name__}: {e}"
            log.exception("MCP integration %s could not be loaded", info.name)
    _found = out
    return out


def get(integration_id: str) -> Integration | None:
    return discover().get(str(integration_id or ""))


def catalog() -> list[dict]:
    """What the "Preset: <name>" choices in the UI's Kind list offer: id, name, description, the
    default server entry, the settings schema."""
    out = []
    for integ in discover().values():
        try:
            schema = integ.settings_model.model_json_schema() if integ.settings_model else None
        except Exception:
            schema = None
        out.append({"id": integ.id, "name": integ.name, "description": integ.description,
                    "preset": integ.preset_entry(), "settings_schema": schema, "hint": integ.hint})
    return out
