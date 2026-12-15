"""LLM routing, all through the Anthropic SDK. What each provider can do lives in providers.py.

A model is a provider plus a model id. `Model` carries both and still is the id as a string, so it can
go straight into `messages.create(model=...)`, into usage records and into comparisons:

    model = llm.fast(settings)            # or llm.smart(settings), llm.ref(provider, model_id)
    client = llm.get_client(model)        # None if its key is missing

A bare string still works and means: the provider configured for that id in Fast or Smart, else the
rule from before there was a table (deepseek... is DeepSeek, the rest Anthropic). That's for older code
and tests; new code passes a Model, because the same id can be served by several providers.
"""
from __future__ import annotations

import re
import threading
from typing import Any, Callable

from . import providers, secrets
from .providers import Provider, legacy_provider

_lock = threading.Lock()
_clients: dict[tuple[str, str, str], object] = {}
_settings: Callable[[], Any] | None = None
_seen_keys: set[str] = set()               # key values used this run, so redact() knows them


class Model(str):
    """A model id that remembers its provider."""
    provider: str

    def __new__(cls, model_id: str, provider: str):
        self = super().__new__(cls, model_id or "")
        self.provider = provider
        return self

    def __repr__(self) -> str:
        return f"Model({str.__repr__(self)}, {self.provider!r})"


def ref(provider: str | None, model_id: str) -> Model:
    """provider empty: the rule for values saved before providers existed."""
    return Model(model_id, provider or legacy_provider(model_id))


def fast(settings: Any) -> Model:
    return _configured(settings, "fast")


def smart(settings: Any) -> Model:
    return _configured(settings, "smart")


def _configured(settings: Any, kind: str) -> Model:
    section = getattr(settings, "llm", settings)
    return ref(getattr(section, f"{kind}_provider", ""), getattr(section, f"{kind}_model"))


def bind_settings(get: Callable[[], Any] | None) -> None:
    """Lets a bare model id find its provider (see the module docstring), and base_url its override."""
    global _settings
    _settings = get


def provider_id(model: Any) -> str:
    p = getattr(model, "provider", None)
    if p:
        return p
    text = str(model or "")
    if _settings is not None:
        try:
            s = _settings()
            for m in (fast(s), smart(s)):
                if m == text:
                    return m.provider
        except Exception:                  # settings aren't there yet: the old rule
            pass
    return legacy_provider(text)


def provider(model: Any) -> Provider:
    return providers.get(provider_id(model))


def key_name(model: Any) -> str:
    return provider(model).key


def base_url(p: Provider) -> str:
    """The provider's address: the user's override where it can change, else the table's."""
    if p.url_editable and _settings is not None:
        try:
            custom = (getattr(_settings().llm, "base_urls", None) or {}).get(p.id)
            if custom and custom.strip():
                return custom.strip().rstrip("/")
        except Exception:
            pass
    return p.base_url


def missing_key_message(model: Any) -> str:
    """What the user hears or reads when the chosen provider has no key: where the key goes, where to choose a
    different provider, and that Anthropic isn't required. No model id: it can be spoken."""
    p = provider(model)
    return (f"I need an API key for {p.label} before I can think. Add one in the Keys tab, or choose a provider "
            f"you already have a key for in the General tab. Any one provider works, not only Anthropic.")


def auth_message(model: Any) -> str:
    return f"My {provider(model).label} API key was rejected. Check it in the Keys tab."


def unreachable_message(model: Any) -> str:
    p = provider(model)
    if p.url_editable:
        return f"I can't reach {p.label} right now. Check that its server is running."
    return f"I can't reach {p.label} right now. Check the internet connection."


def _credential(p: Provider, key: str | None) -> dict:
    """Always one explicit credential: the SDK reads ANTHROPIC_API_KEY from the environment otherwise,
    and would send it to whichever address this client points at."""
    if p.auth == "api_key":
        return {"api_key": key}
    return {"auth_token": key or p.placeholder_token}


def _headers(p: Provider) -> dict[str, str]:
    h = {"User-Agent": providers.USER_AGENT, **dict(p.headers)}
    if p.session_header:
        h[p.session_header] = providers.session_id()
    return h


def get_client(model: Any, timeout: float = 90):
    """Cached AsyncAnthropic for the model's provider, or None if a key it needs is missing."""
    import anthropic

    p = provider(model)
    key = secrets.get(p.key) if p.key else None
    if p.key and not key and not p.key_optional:
        return None
    if key:
        _seen_keys.add(key)
    url = base_url(p)
    with _lock:
        c = _clients.get((p.id, key or "", url))
        if c is None:
            kw: dict = {**_credential(p, key), "max_retries": 2, "timeout": timeout, "default_headers": _headers(p)}
            if url:
                kw["base_url"] = url
            c = anthropic.AsyncAnthropic(**kw)
            _clients[(p.id, key or "", url)] = c
        return c


def reset_clients() -> None:
    with _lock:
        _clients.clear()


def new_conversation() -> None:
    """A cleared conversation gets a new session id where a provider routes on one."""
    providers.new_session()
    with _lock:
        for k in [k for k in _clients if providers.get(k[0]).session_header]:
            del _clients[k]


# ------------------------------------------------------------------------ what a model can do
_CLAUDE = re.compile(r"(?:^|/)claude-(haiku|sonnet)-5[-.]5")


def effort_for(model: Any, effort: str | None) -> str | None:
    """Map Connor's effort setting onto what the provider accepts (None = don't send)."""
    if not effort or effort == "default":
        return None
    table = provider(model).effort
    return None if table is None else table.get(effort)


def quick_options(model: Any, effort: str = "low", thinking: bool = False) -> dict:
    """Request options for short, cheap calls (a reply, a one-line summary): low effort and no
    up-front thinking - otherwise a small max_tokens budget can be spent on thinking alone and the
    answer comes back empty. Haiku 5.5 accepts thinking=disabled and Sonnet 5.5
    thinking=between_tools, both only at effort <= high. The same models keep that rule behind a
    gateway; any other model follows its provider's thinking_off."""
    extra: dict = {}
    mapped = effort_for(model, effort)
    if mapped:
        extra["output_config"] = {"effort": mapped}
    if thinking:
        return extra
    claude = _CLAUDE.search(str(model))
    if claude:
        if effort in ("low", "medium", "high", "default"):
            extra["thinking"] = {"type": "disabled" if claude.group(1) == "haiku" else "between_tools"}
        return extra
    off = provider(model).thinking_off
    if off:
        extra["thinking"] = {"type": off}
    return extra


def model_info(model: Any) -> dict:
    """The model's own entry in the cached list, if there is one: the gateway knows it best."""
    from . import provider_models           # imports this module
    return provider_models.info(provider_id(model), str(model))


def supports_images(model: Any) -> bool:
    p = provider(model)
    if str(model) in p.no_image_models:
        return False
    listed = model_info(model).get("images")
    return p.images if listed is None else bool(listed)


def tool_search_mode(model: Any) -> str:
    """native | portable | none. On a gateway that passes Claude through, a list entry can say a
    model has native search even though the provider as a whole doesn't offer it."""
    p = provider(model)
    if p.tool_search == "none" and model_info(model).get("tool_search"):
        return "native"
    return p.tool_search


def supports_tool_search(model: Any) -> bool:
    """Does the provider's endpoint search for tools itself (native or portable)?"""
    return tool_search_mode(model) != "none"


def local_tool_search(model: Any) -> bool:
    """Connor searches for the tools itself (agent/local_search.py): exactly the providers that don't.
    Never both: a provider with server tool search keeps it, request for request as it was."""
    return tool_search_mode(model) == "none"


def supports_web_search(model: Any) -> bool:
    return any(t.web_search for t in provider(model).server_tools)


def supports_web_fetch(model: Any) -> bool:
    return any(t.web_fetch for t in provider(model).server_tools)


def request_extras(model: Any, deferred: bool) -> dict:
    """Extra request-body fields for this provider. OpenRouter's portable tool search takes a
    top-level field the SDK doesn't know about, so it goes in extra_body."""
    if deferred and tool_search_mode(model) == "portable":
        return {"extra_body": {"deferred_tools": {"protocol": "v1", "profile": "portable", "validation": "runtime",
                                                  "search": {"type": "bm25", "max_results": 5}}}}
    return {}


def web_tools(model: Any, version: int, web_search: bool, web_fetch: bool, max_uses: int, tz: str = "") -> list[dict]:
    """Server tools for this model. version: how many generations this provider has already refused
    (the agent counts them, past the end means none left)."""
    p = provider(model)
    if not p.server_tools or version >= len(p.server_tools):
        return []
    ver = p.server_tools[version]
    tools: list[dict] = []
    if web_search and ver.web_search:
        ws: dict = {"type": ver.web_search, "name": "web_search", "max_uses": max_uses}
        if tz and p.web_search_location:
            ws["user_location"] = {"type": "approximate", "timezone": tz}
        tools.append(ws)
    if web_fetch and ver.web_fetch:
        if ver.web_fetch.startswith("openrouter:"):        # OpenRouter's own shape, no name of its own
            tools.append({"type": ver.web_fetch, "parameters": {"max_uses": 3}})
        else:
            tools.append({"type": ver.web_fetch, "name": "web_fetch", "max_uses": 3})
    return tools


def strip_cache_control(model: Any, value: Any) -> Any:
    """Requests for a provider documented as not supporting cache_control go without it."""
    if not provider(model).strip_cache_control:
        return value
    if isinstance(value, list):
        return [strip_cache_control(model, v) for v in value]
    if isinstance(value, dict):
        return {k: strip_cache_control(model, v) for k, v in value.items() if k != "cache_control"}
    return value


# ------------------------------------------------------------------------ keeping keys out of logs
# The named headers come first: "Authorization: Bearer abc" has to go whole, not leave abc behind.
_KEY_SHAPES = re.compile(
    r"(?i:(?:x-api-key|api[_-]?key|authorization|auth[_-]?token)[\"']?\s*[:=]\s*[\"']?(?:bearer\s+)?)[^\s\"',}]{4,}"
    r"|(?i:\bbearer)\s+[A-Za-z0-9._~+/=\-]{8,}"
    r"|\b(?:sk-ant-|sk-or-|oc_sk_)[A-Za-z0-9_\-]{8,}"
    r"|\bsk-[A-Za-z0-9_\-]{16,}")


def redact(text: Any) -> str:
    """The text with anything shaped like a key, or equal to a key used this run, taken out."""
    out = str(text)
    for k in _seen_keys:
        if len(k) >= 6:
            out = out.replace(k, "[key removed]")
    return _KEY_SHAPES.sub("[key removed]", out)


def forget_keys() -> None:
    _seen_keys.clear()


def remember_key(value: str | None) -> None:
    if value:
        _seen_keys.add(value)
