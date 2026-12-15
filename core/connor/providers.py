"""The LLM providers Connor can talk to: the one table every provider decision reads.

All of them serve an Anthropic Messages-compatible API, so the Anthropic SDK stays and only
base_url, the credential and a few headers change. What a provider can't do is written here, once;
llm.py, the agent and the UI ask this table instead of looking at model names. The 400 fallbacks in
the agent stay as the safety net for what a table can't know (a gateway changes, a model differs).

Sources, read 2026-11: OpenRouter openrouter.ai/docs (Messages, server tools, OAuth PKCE); OpenCode
opencode.ai/docs/go, /docs/console/api/inference, /docs/console/harnesses; Kimi
platform.kimi.ai/docs/api/messages; MiniMax platform.minimax.io/docs/api-reference/text-anthropic-api;
Ollama docs.ollama.com/api/anthropic-compatibility; LM Studio lmstudio.ai/docs/developer/anthropic-compat.

No imports from the rest of Connor except the version: config.py reads legacy_provider from here.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass

from . import __version__

USER_AGENT = f"Connor/{__version__}"

# Stable for one run: OpenCode routes on it and reuses its prompt cache. A new conversation gets a
# new one (new_session), since the header's meaning is one id per conversation.
_session_id = f"ses_{uuid.uuid4().hex}"


def session_id() -> str:
    return _session_id


def new_session() -> str:
    global _session_id
    _session_id = f"ses_{uuid.uuid4().hex}"
    return _session_id


@dataclass(frozen=True)
class ServerTools:
    """One generation of server tool types, by their tools[].type. "" = not offered."""
    web_search: str = ""
    web_fetch: str = ""


@dataclass(frozen=True)
class Provider:
    id: str
    label: str
    base_url: str                        # "" = the SDK's own default (Anthropic only)
    key: str = ""                        # secret name; "" = this provider has no key
    key_optional: bool = False           # works without one (local Ollama), a key adds something
    key_note: str = ""                   # shown beside the key field
    # api_key: the SDK's api_key argument (what Anthropic and DeepSeek have always used).
    # bearer: the SDK's auth_token argument. none: a placeholder token, because the SDK refuses to
    # send a request with no credential at all and local servers ignore it. Explicit in every case:
    # with no explicit credential the SDK would read ANTHROPIC_API_KEY from the environment and send
    # the owner's Anthropic key to whichever gateway this client points at.
    auth: str = "bearer"
    placeholder_token: str = ""
    url_editable: bool = False           # the user can point it elsewhere (local servers)
    headers: tuple[tuple[str, str], ...] = ()    # extra headers, on top of the user agent
    session_header: str = ""             # gets session_id()
    models_url: str = ""                 # absolute, or relative to the (editable) base URL with {base}
    models_need_key: bool = False
    key_check_url: str = ""              # a free call that proves the key, where the list is public
    # the Messages API only serves these, whatever a wider list says (empty: whatever the list says)
    static_models: tuple[str, ...] = ()
    models_only_static: bool = False
    # capabilities
    images: bool = True                  # the default; a model's own list entry wins over it
    no_image_models: tuple[str, ...] = ()
    # native | portable (OpenRouter's router-built) | none: the endpoint has no tool search, so Connor
    # runs its own (agent/local_search.py: eager tools plus a tool_search tool, found tools load per turn)
    tool_search: str = "none"
    server_tools: tuple[ServerTools, ...] = ()   # newest first; the agent falls back once on a 400
    web_search_location: bool = False    # web_search takes user_location
    prompt_cache: bool = False           # cache_control does something here
    strip_cache_control: bool = False    # documented as not supported: leave it out of requests
    # Connor's effort setting -> what the provider accepts. None: don't send output_config at all.
    effort: dict[str, str] | None = None
    # How a quick call turns thinking off, for non-Claude models. None: send nothing, the model's
    # default stands (some always think and answer 400 to "disabled").
    thinking_off: str | None = None
    count_tokens: bool = False           # free /count_tokens endpoint
    reports_cost: bool = False           # usage.cost is the real charge
    login: str = ""                      # "oauth_pkce": Sign in button on the Keys tab
    where: str = ""                      # where to get a key, in plain words
    note: str = ""                       # one sentence on the Keys tab


_SAME = {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max"}
_LOW_HIGH_MAX = {"low": "low", "medium": "high", "high": "high", "xhigh": "max", "max": "max"}
_APP_HEADERS = (("HTTP-Referer", "https://localhost/connor"), ("X-Title", "Connor"))    # as in WIKIMEDIA_HEADERS

TABLE: dict[str, Provider] = {p.id: p for p in (
    Provider(
        id="anthropic", label="Anthropic", base_url="", key="anthropic_api_key", auth="api_key",
        models_url="https://api.anthropic.com/v1/models?limit=1000", models_need_key=True,
        static_models=("claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5", "claude-fable-5-1"),
        tool_search="native",
        server_tools=(ServerTools("web_search_20260318", "web_fetch_20260318"),
                      ServerTools("web_search_20250305", "web_fetch_20250910")),
        web_search_location=True, prompt_cache=True, effort=_SAME, count_tokens=True,
        where="console.anthropic.com, API Keys"),
    Provider(
        id="deepseek", label="DeepSeek", base_url="https://api.deepseek.com/anthropic", key="deepseek_api_key",
        auth="api_key", models_url="https://api.deepseek.com/models", models_need_key=True,
        static_models=("deepseek-flash", "deepseek-v4-pro"), no_image_models=("deepseek-v4-pro",),
        server_tools=(ServerTools("web_search_20250305", ""),), effort=_LOW_HIGH_MAX, thinking_off="disabled",
        where="platform.deepseek.com, API keys"),
    Provider(
        id="openrouter", label="OpenRouter", base_url="https://openrouter.ai/api", key="openrouter_api_key",
        headers=_APP_HEADERS, models_url="https://openrouter.ai/api/v1/models",
        key_check_url="https://openrouter.ai/api/v1/key", tool_search="portable",
        server_tools=(ServerTools("web_search_20260209", "openrouter:web_fetch"),
                      ServerTools("web_search_20250305", "openrouter:web_fetch")),
        web_search_location=True, prompt_cache=True, effort=_SAME, thinking_off="disabled",
        reports_cost=True, login="oauth_pkce", where="openrouter.ai, Keys, or Sign in here",
        note="One key for many models. Pays from your OpenRouter credits."),
    Provider(
        id="opencode_go", label="OpenCode Go", base_url="https://opencode.ai/inference/go/anthropic",
        key="opencode_go_api_key", session_header="x-opencode-session",
        models_url="https://opencode.ai/inference/go/v1/models",
        prompt_cache=True, effort=_SAME, reports_cost=True, where="opencode.ai/console, Account, Personal API keys",
        key_note="A key from a workspace subscribed to Go.",
        note="A monthly plan OpenCode designed for coding agents, so a voice assistant isn't its typical traffic. "
             "For scripts and integrations OpenCode points to Zen."),
    Provider(
        id="opencode_zen", label="OpenCode Zen", base_url="https://opencode.ai/inference/anthropic",
        key="opencode_zen_api_key", session_header="x-opencode-session",
        models_url="https://opencode.ai/inference/v1/models",
        prompt_cache=True, effort=_SAME, reports_cost=True, where="opencode.ai/console, Account, Personal API keys",
        key_note="A key from a workspace with credits.",
        note="Pay as you go, for scripts and integrations. Free models work only inside OpenCode."),
    Provider(
        id="kimi", label="Kimi (Moonshot)", base_url="https://api.moonshot.ai/anthropic", key="moonshot_api_key",
        models_url="https://api.moonshot.ai/v1/models", models_need_key=True,
        static_models=("kimi-k3.1-pro", "kimi-k3.1-pro-highspeed", "kimi-k3"), models_only_static=True,
        effort=_LOW_HIGH_MAX, where="platform.kimi.ai, Console, API keys",
        note="This API serves the K3 models only."),
    Provider(
        id="minimax", label="MiniMax", base_url="https://api.minimax.io/anthropic", key="minimax_api_key",
        static_models=("MiniMax-M3.1-Flash", "MiniMax-M3"), models_only_static=True, effort=_SAME,
        count_tokens=True, where="platform.minimax.io, API keys",
        note="This API serves two models. It has no free check, so Test can only send a tiny request."),
    Provider(
        id="ollama", label="Ollama", base_url="http://localhost:11434", key="ollama_api_key", key_optional=True,
        key_note="Only for Ollama's cloud, https://ollama.com as the address. A local server needs none.",
        placeholder_token="ollama", url_editable=True, models_url="{base}/api/tags",
        strip_cache_control=True, effort=_SAME, thinking_off="disabled", where="ollama.com, Settings, Keys",
        note="Runs on this PC. The model has to be pulled first."),
    Provider(
        id="lmstudio", label="LM Studio", base_url="http://localhost:1234", auth="none",
        placeholder_token="lmstudio", url_editable=True, models_url="{base}/v1/models",
        strip_cache_control=True, note="Runs on this PC. Start its local server first."),
)}

DEFAULT = "anthropic"


def legacy_provider(model: str) -> str:
    """The rule from before there was a table. Only for values with no provider stored: a migrating
    settings file, and a bare model id handed in by older code."""
    return "deepseek" if (model or "").startswith("deepseek") else "anthropic"


def get(provider_id: str | None) -> Provider:
    """The provider, or Anthropic for an id this version doesn't know (a value edited by hand must
    not take the whole assistant down)."""
    return TABLE.get(provider_id or "", TABLE[DEFAULT])


def key_names() -> frozenset[str]:
    return frozenset(p.key for p in TABLE.values() if p.key)


def public(p: Provider) -> dict:
    """What the Keys tab and the pickers need. No secret values."""
    return {
        "id": p.id, "label": p.label, "base_url": p.base_url, "key": p.key, "key_optional": p.key_optional,
        "key_note": p.key_note, "needs_key": bool(p.key) and not p.key_optional, "url_editable": p.url_editable,
        "free_check": bool(p.models_url), "models_need_key": p.models_need_key, "login": p.login,
        "where": p.where, "note": p.note, "images": p.images, "no_image_models": list(p.no_image_models),
        "tool_search": p.tool_search,
        "web_search": any(t.web_search for t in p.server_tools), "web_fetch": any(t.web_fetch for t in p.server_tools),
        "prompt_cache": p.prompt_cache, "reports_cost": p.reports_cost, "static_models": list(p.static_models),
    }
