"""Each provider's model list, cached in data/llm_models.json, plus the Keys tab's last test results.

Lists only ever come from a free GET (no key, or a key that costs nothing to use). `info` is what the
agent reads while a turn runs, so it never touches the network and never raises. Nothing secret is
stored here: ids, names, capabilities and a redacted one-line result.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any

from . import llm, paths, secrets
from .providers import USER_AGENT, Provider

log = logging.getLogger(__name__)

TTL_S = 24 * 3600
REQUEST_TIMEOUT_S = 15

_lock = threading.Lock()
_cache: dict | None = None          # {"models": {pid: {"fetched", "models"}}, "tests": {pid: result}}
_cache_file = None                  # None: paths.DATA / llm_models.json (tests point it elsewhere)


def _path():
    return _cache_file or paths.DATA / "llm_models.json"


def _load() -> dict:
    global _cache
    with _lock:
        if _cache is None:
            try:
                d = json.loads(_path().read_text(encoding="utf-8"))
                _cache = d if isinstance(d, dict) else {}
            except (OSError, ValueError):
                _cache = {}
            _cache.setdefault("models", {})
            _cache.setdefault("tests", {})
        return _cache


def _save() -> None:
    try:
        p = _path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        with _lock:
            tmp.write_text(json.dumps(_cache), encoding="utf-8")
        tmp.replace(p)
    except OSError as e:
        log.warning("could not save the model lists: %s", type(e).__name__)


def info(provider_id: str, model_id: str) -> dict:
    """The cached entry for one model, {} when the list hasn't got it."""
    try:
        for m in (_load()["models"].get(provider_id) or {}).get("models") or []:
            if m.get("id") == model_id:
                return m
    except Exception:  # noqa: BLE001 - a turn must never fail on this
        log.debug("model info failed", exc_info=True)
    return {}


def last_test(provider_id: str) -> dict | None:
    return _load()["tests"].get(provider_id)


def set_test(provider_id: str, result: dict) -> dict:
    _load()["tests"][provider_id] = {**result, "ts": time.time()}
    _save()
    return _load()["tests"][provider_id]


# --------------------------------------------------------------------------- reading a list
def _entry(raw: dict) -> dict | None:
    """One model from any of the list formats. Unknown stays None: the UI only warns about what a
    list actually says, and a list that says nothing warns about nothing."""
    mid = raw.get("id") or raw.get("name") or raw.get("model")
    if not mid or not isinstance(mid, str):
        return None
    if raw.get("type") not in (None, "chat", "model"):      # embeddings, images: not for talking to
        return None
    entry: dict[str, Any] = {"id": mid, "name": raw.get("display_name") or raw.get("name") or mid,
                             "images": None, "tools": None, "tool_search": None}
    arch = raw.get("architecture")
    if isinstance(arch, dict) and isinstance(arch.get("input_modalities"), list):      # OpenRouter
        entry["images"] = "image" in arch["input_modalities"]
    params = raw.get("supported_parameters")
    if isinstance(params, list):
        entry["tools"] = "tools" in params
    modal = raw.get("modalities")
    if isinstance(modal, dict) and isinstance(modal.get("input"), list):               # OpenCode
        entry["images"] = any(str(x).startswith("image") for x in modal["input"])
    caps = raw.get("capabilities")
    if isinstance(caps, dict) and isinstance(caps.get("tools"), dict) and "supported" in caps["tools"]:
        entry["tools"] = bool(caps["tools"]["supported"])
    messages = (raw.get("api") or {}).get("messages") if isinstance(raw.get("api"), dict) else None
    if isinstance(messages, dict):      # served natively over Messages, so its own features pass through
        tools = (messages.get("capabilities") or {}).get("tools") or {}
        entry["tool_search"] = bool(tools.get("search"))
    return entry


def parse(p: Provider, payload: Any) -> list[dict]:
    rows = []
    if isinstance(payload, dict):
        rows = payload.get("data") or payload.get("models") or []
    out = [e for e in (_entry(r) for r in rows if isinstance(r, dict)) if e]
    if p.models_only_static:
        names = {e["id"]: e for e in out}
        return [names.get(m) or _plain(m) for m in p.static_models]
    return sorted(out, key=lambda e: e["id"].lower())


def _plain(model_id: str) -> dict:
    return {"id": model_id, "name": model_id, "images": None, "tools": None, "tool_search": None}


def _static(p: Provider) -> list[dict]:
    return [_plain(m) for m in p.static_models]


def models_url(p: Provider) -> str:
    return p.models_url.replace("{base}", llm.base_url(p).rstrip("/"))


def request_headers(p: Provider, key: str | None) -> dict[str, str]:
    """For a plain GET. Never logged."""
    h = {"User-Agent": USER_AGENT, **dict(p.headers)}
    if key:
        h["Authorization"] = f"Bearer {key}"
        if p.auth == "api_key":          # Anthropic's own endpoints document these two
            h["x-api-key"] = key
            h["anthropic-version"] = "2023-06-01"
    return h


async def fetch_json(url: str, headers: dict[str, str]) -> tuple[int, Any]:
    """(status, parsed body or None). Connection problems raise. Tests replace this."""
    import aiohttp
    timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_S)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url, headers=headers) as r:
            try:
                return r.status, await r.json(content_type=None)
            except ValueError:
                return r.status, None


async def models(provider: Provider, refresh: bool = False) -> dict:
    """The list for the pickers. Falls back to the cached list and then to the table's own, so a
    picker is never empty just because a server is off. -> {models, fetched, source, error}."""
    entry = _load()["models"].get(provider.id) or {}
    fresh = entry.get("models") and time.time() - float(entry.get("fetched") or 0) < TTL_S
    if fresh and not refresh:
        return {"models": entry["models"], "fetched": entry["fetched"], "source": "cache", "error": ""}
    error = ""
    url = models_url(provider)
    key = secrets.get(provider.key) if provider.key else None
    if not url or provider.models_only_static:
        return {"models": _static(provider), "fetched": 0, "source": "table", "error": ""}
    if provider.models_need_key and not key:
        error = f"Add a {provider.label} key to list its models."
    else:
        try:
            status, payload = await fetch_json(url, request_headers(provider, key))
            if status == 200:
                found = parse(provider, payload)
                if found:
                    _load()["models"][provider.id] = {"fetched": time.time(), "models": found}
                    _save()
                    return {"models": found, "fetched": _load()["models"][provider.id]["fetched"],
                            "source": "list", "error": ""}
                error = f"{provider.label} sent an empty list."
            elif status in (401, 403):
                error = f"{provider.label} refused the key."
            else:
                error = f"{provider.label} answered {status}."
        except Exception as e:  # noqa: BLE001 - offline, server off, bad address
            log.info("model list for %s failed: %s", provider.id, type(e).__name__)
            error = llm.unreachable_message(llm.Model("", provider.id))
    if entry.get("models"):
        return {"models": entry["models"], "fetched": entry.get("fetched") or 0, "source": "cache", "error": error}
    return {"models": _static(provider), "fetched": 0, "source": "table", "error": error}
