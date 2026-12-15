"""Built-in hub commands: settings, secrets, status."""
from __future__ import annotations

import logging

from . import secrets

log = logging.getLogger(__name__)


def register_builtin_commands(core) -> None:
    hub = core.hub
    from . import provider_commands, usage
    usage.register(hub)

    async def secret_changed(name: str) -> dict:
        """After a key changed: tell the UI, and let what depends on it re-init its clients."""
        st = secrets.status()
        await hub.emit("secrets", st)
        for svc in core.services.values():
            fn = getattr(svc, "on_secrets_changed", None)
            if fn:
                try:
                    r = fn(name)
                    if hasattr(r, "__await__"):
                        await r
                except Exception:
                    log.exception("on_secrets_changed failed for %s", getattr(svc, "name", svc))
        mm = getattr(core, "modules", None)
        if mm is not None:
            try:
                await mm.on_secrets_changed(name)
            except Exception:
                log.exception("modules on_secrets_changed failed")
        return st

    provider_commands.register(hub, core, secret_changed)

    @hub.command("client.register")
    def _client_register(data, client):
        """A client says what it can do for the core (Electron main: "card_render")."""
        client.caps = {str(c) for c in data.get("caps") or []}
        return {"ok": True}

    @hub.command("settings.get")
    def _get(data, client):
        return {"settings": core.settings.s.model_dump(), "schema": core.settings.schema()}

    @hub.command("settings.update")
    async def _update(data, client):
        new = core.settings.update(data.get("patch") or {})
        await hub.emit("settings", {"settings": new.model_dump()})
        return {"settings": new.model_dump()}

    @hub.command("secrets.status")
    def _sstatus(data, client):
        return secrets.status()

    @hub.command("secrets.set")
    async def _sset(data, client):
        secrets.set(data["name"], data.get("value"))
        return await secret_changed(data["name"])

    @hub.command("status.get")
    def _status(data, client):
        from .tools import failed, registry
        return {
            "state": hub.state,
            "services": list(core.services),
            "service_errors": core.service_errors,
            "tools": sorted(t.name for t in registry.available(core)),
            "tool_import_errors": failed,
            "modules": {m["id"]: m["status"] for m in core.modules.list()} if getattr(core, "modules", None) else {},
        }
