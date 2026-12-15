"""Hub commands behind the Keys tab and the model pickers (docs/protocol.md, LLM providers)."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from . import llm, provider_login, provider_models, providers, secrets
from .providers import Provider

log = logging.getLogger(__name__)

_PING_TOOL = {"name": "ping", "description": "Answers pong. Call it when asked to.",
              "input_schema": {"type": "object", "properties": {}}}


def _row(p: Provider) -> dict:
    key = secrets.get(p.key) if p.key else None
    return {**providers.public(p), "base_url": llm.base_url(p), "default_url": p.base_url,
            "key_set": bool(key), "key_hint": ("…" + key[-4:]) if key else None,
            "last_test": provider_models.last_test(p.id)}


def provider_rows() -> list[dict]:
    return [_row(p) for p in providers.TABLE.values()]


async def free_check(p: Provider) -> dict:
    """The check that costs nothing. key_checked: did this prove the key, or only reach the server?"""
    if not p.models_url:
        return {"ok": None, "step": "free", "key_checked": False,
                "message": f"{p.label} has no free check. Send a tiny request to test it."}
    key = secrets.get(p.key) if p.key else None
    if p.models_need_key and not key:
        return {"ok": False, "step": "free", "key_checked": False, "message": f"Add a {p.label} key first."}
    url = p.key_check_url if (key and p.key_check_url) else provider_models.models_url(p)
    try:
        status, _ = await provider_models.fetch_json(url, provider_models.request_headers(p, key))
    except Exception as e:  # noqa: BLE001 - offline, server off, bad address
        log.info("free check of %s failed: %s", p.id, type(e).__name__)
        return {"ok": False, "step": "free", "key_checked": False,
                "message": llm.unreachable_message(llm.Model("", p.id))}
    if status in (401, 403):
        return {"ok": False, "step": "free", "key_checked": True, "message": f"{p.label} refused the key."}
    if status != 200:
        return {"ok": False, "step": "free", "key_checked": False, "message": f"{p.label} answered {status}."}
    proved = bool(key and (p.models_need_key or p.key_check_url))
    listed = await provider_models.models(p, refresh=True)
    count = len(listed["models"])
    if proved:
        return {"ok": True, "step": "free", "key_checked": True, "message": f"Key accepted. {count} models listed."}
    if p.key and key:
        return {"ok": True, "step": "free", "key_checked": False,
                "message": f"Reached {p.label}, {count} models. This free check doesn't prove the key: send a tiny request for that."}
    if p.key and not p.key_optional:
        return {"ok": False, "step": "free", "key_checked": False,
                "message": f"Reached {p.label}, {count} models, but no key is set."}
    return {"ok": True, "step": "free", "key_checked": False, "message": f"Reached {p.label}. {count} models listed."}


def _test_model(p: Provider, core: Any, wanted: str = "") -> str:
    if wanted:
        return wanted
    s = core.settings.s
    for m in (llm.fast(s), llm.smart(s)):
        if m.provider == p.id:
            return str(m)
    entry = provider_models._load()["models"].get(p.id) or {}
    for m in entry.get("models") or []:
        if m.get("tools") is not False:
            return m["id"]
    return p.static_models[0] if p.static_models else ""


async def tiny_request(p: Provider, core: Any, wanted: str = "") -> dict:
    """One short tool-call request, which the user started knowing it costs a fraction of a cent."""
    from .usage import record
    name = _test_model(p, core, wanted)
    if not name:
        return {"ok": False, "step": "request", "key_checked": False, "message": "Pick a model for this provider first."}
    model = llm.ref(p.id, name)
    client = await asyncio.to_thread(llm.get_client, model, 30)
    if client is None:
        return {"ok": False, "step": "request", "key_checked": False, "message": f"Add a {p.label} key first."}
    import anthropic                     # loaded by get_client, off the event loop
    request = {"model": model, "max_tokens": 300, "tools": [_PING_TOOL],
               "messages": [{"role": "user", "content": "Call the ping tool once."}]}
    try:
        try:
            resp = await client.messages.create(**request, **llm.quick_options(model, "low", False))
        except anthropic.BadRequestError:       # options this model rejects: plain request
            resp = await client.messages.create(**request)
    except anthropic.AuthenticationError:
        return {"ok": False, "step": "request", "key_checked": True, "message": f"{p.label} refused the key."}
    except anthropic.NotFoundError:
        return {"ok": False, "step": "request", "key_checked": False, "message": f"{p.label} doesn't offer {name}."}
    except anthropic.APIConnectionError:
        return {"ok": False, "step": "request", "key_checked": False, "message": llm.unreachable_message(model)}
    except anthropic.APIStatusError as e:
        log.info("tiny request to %s failed: %s", p.id, llm.redact(e))
        return {"ok": False, "step": "request", "key_checked": False,
                "message": f"{p.label} answered {getattr(e, 'status_code', 'with an error')}."}
    record("provider_test", model, getattr(resp, "usage", None))
    called = any(getattr(b, "type", "") == "tool_use" for b in (getattr(resp, "content", None) or []))
    return {"ok": True, "step": "request", "key_checked": True, "tool_call": called, "model": name,
            "message": f"{name} answered and called the tool." if called
            else f"{name} answered, but didn't call the tool, so Connor's tools may not work with it."}


def register(hub, core, notify_secret) -> None:
    """notify_secret(name): what secrets.set does after storing a key (builtin.py)."""
    sign_ins: dict[str, provider_login.SignIn] = {}

    def known(data: dict) -> Provider:
        pid = str(data.get("provider") or "")
        if pid not in providers.TABLE:
            raise ValueError(f"No provider {pid}")
        return providers.TABLE[pid]

    @hub.command("llm.providers")
    async def _providers(data, client):
        return {"providers": await asyncio.to_thread(provider_rows)}

    @hub.command("llm.models")
    async def _models(data, client):
        p = known(data)
        return {"provider": p.id, **await provider_models.models(p, refresh=bool(data.get("refresh")))}

    @hub.command("llm.provider.test")
    async def _test(data, client):
        p = known(data)
        if data.get("live"):
            result = await tiny_request(p, core, str(data.get("model") or ""))
        else:
            result = await free_check(p)
        result["message"] = llm.redact(result.get("message", ""))
        saved = provider_models.set_test(p.id, result)
        await hub.emit("llm.providers", {"providers": await asyncio.to_thread(provider_rows)})
        return saved

    @hub.command("llm.provider.sign_in")
    async def _sign_in(data, client):
        p = known(data)
        if p.login != "oauth_pkce":
            raise ValueError(f"{p.label} has no sign-in here. Use a key.")

        async def done(result: dict) -> None:
            if result.get("ok"):
                llm.reset_clients()
                await notify_secret(p.key)
            await hub.emit("llm.provider.signed_in", {"provider": p.id, **result})

        flow = sign_ins.get(p.id)
        if flow is None:
            flow = sign_ins[p.id] = provider_login.SignIn(done)
        url = await flow.start()
        return {"ok": True, "url": url}

    @hub.command("llm.provider.sign_in_cancel")
    async def _sign_in_cancel(data, client):
        p = known(data)
        flow = sign_ins.get(p.id)
        if flow is not None:
            await flow.cancel()
        return {"ok": True}
