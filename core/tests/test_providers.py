"""The provider table and everything that reads it, with fakes: no real network, no paid call. A local
loopback socket is the one real connection here, standing in for the browser's return to Connor."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
from pathlib import Path
from types import SimpleNamespace as NS
from urllib.parse import parse_qs, urlsplit

import pytest

from connor import llm, logsetup, provider_commands, provider_login, provider_models, providers, secrets, usage
from connor.config import LLM, Settings, SettingsStore
from connor.modules.discord.settings import DiscordSettings
from connor.providers import TABLE

REPO = Path(__file__).resolve().parents[2]
KEYS = {"anthropic_api_key": "sk-ant-owner-anthropic-key", "deepseek_api_key": "sk-deepseekdeepseekdeepseek",
        "openrouter_api_key": "sk-or-v1-openrouterkey", "opencode_go_api_key": "oc_sk_gokey_1234",
        "opencode_zen_api_key": "oc_sk_zenkey_5678", "moonshot_api_key": "sk-moonshotmoonshotmoonshot",
        "minimax_api_key": "minimax-secret-value", "ollama_api_key": "ollama-cloud-key"}


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    monkeypatch.setattr(provider_models, "_cache_file", tmp_path / "llm_models.json")
    monkeypatch.setattr(provider_models, "_cache", None)
    monkeypatch.setattr(llm, "_settings", None)
    monkeypatch.setattr(llm, "_seen_keys", set())
    # the env must never decide anything here: the SDK reads these when it isn't told otherwise
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(secrets, "get", lambda name: None)      # never the real Credential Manager
    llm.reset_clients()
    yield
    llm.reset_clients()


@pytest.fixture
def keys(monkeypatch):
    stored = dict(KEYS)
    monkeypatch.setattr(secrets, "get", lambda name: stored.get(name))
    return stored


def sent(model, reply=None):
    """The real SDK client from get_client, with a fake transport: what really goes on the wire."""
    import httpx2
    seen = {}

    def handler(request):
        seen.update(url=str(request.url), headers=dict(request.headers), body=json.loads(request.content))
        return httpx2.Response(200, json=reply or {"id": "m", "type": "message", "role": "assistant", "model": str(model),
                                                   "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                                                   "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}})
    client = llm.get_client(model)
    client._client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler), base_url=client.base_url)
    asyncio.run(client.messages.create(model=model, max_tokens=5, messages=[{"role": "user", "content": "x"}]))
    return seen


# --------------------------------------------------------------------------- base URL, auth, headers
WIRE = [
    ("anthropic", "claude-haiku-5-5", "https://api.anthropic.com/v1/messages", "anthropic_api_key"),
    ("deepseek", "deepseek-flash", "https://api.deepseek.com/anthropic/v1/messages", "deepseek_api_key"),
    ("openrouter", "anthropic/claude-haiku-5.5", "https://openrouter.ai/api/v1/messages", "openrouter_api_key"),
    ("opencode_go", "kimi-k3", "https://opencode.ai/inference/go/anthropic/v1/messages", "opencode_go_api_key"),
    ("opencode_zen", "claude-sonnet-5-5", "https://opencode.ai/inference/anthropic/v1/messages", "opencode_zen_api_key"),
    ("kimi", "kimi-k3", "https://api.moonshot.ai/anthropic/v1/messages", "moonshot_api_key"),
    ("minimax", "MiniMax-M3", "https://api.minimax.io/anthropic/v1/messages", "minimax_api_key"),
    ("ollama", "local-model", "http://localhost:11434/v1/messages", "ollama_api_key"),
]


@pytest.mark.parametrize("pid,model,url,key", WIRE)
def test_each_provider_gets_its_own_address_and_key(keys, pid, model, url, key):
    seen = sent(llm.ref(pid, model))
    assert seen["url"] == url
    carried = seen["headers"].get("authorization", "") + seen["headers"].get("x-api-key", "")
    assert KEYS[key] in carried
    for other, value in KEYS.items():
        if other != key:
            assert value not in json.dumps(seen["headers"]), f"{pid} was sent the {other}"


def test_the_environment_key_never_goes_to_a_gateway(keys, monkeypatch):
    """With no explicit credential the SDK reads this variable, and would send it to any address."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-from-the-environment")
    for pid, model in (("openrouter", "a/b"), ("lmstudio", "local"), ("ollama", "local")):
        assert "from-the-environment" not in json.dumps(sent(llm.ref(pid, model))["headers"])


def test_a_local_server_needs_no_key(keys):
    keys.clear()
    assert llm.get_client(llm.ref("anthropic", "claude-haiku-5-5")) is None
    seen = sent(llm.ref("lmstudio", "local"))
    assert seen["url"] == "http://localhost:1234/v1/messages" and "lmstudio" in seen["headers"]["authorization"]
    assert "ollama" in sent(llm.ref("ollama", "local"))["headers"]["authorization"]


def test_every_request_says_it_is_connor_and_openrouter_gets_its_app_headers(keys):
    from connor import __version__
    for pid, model, *_ in WIRE:
        assert sent(llm.ref(pid, model))["headers"]["user-agent"] == f"Connor/{__version__}"
    h = sent(llm.ref("openrouter", "a/b"))["headers"]
    assert h["x-title"] == "Connor" and h["http-referer"]


def test_opencode_gets_a_stable_session_header_and_a_new_one_per_conversation(keys):
    model = llm.ref("opencode_go", "kimi-k3")
    first = sent(model)["headers"]["x-opencode-session"]
    assert first.startswith("ses_") and sent(model)["headers"]["x-opencode-session"] == first
    llm.new_conversation()
    assert sent(model)["headers"]["x-opencode-session"] != first
    assert "x-opencode-session" not in sent(llm.ref("openrouter", "a/b"))["headers"]


def test_a_base_url_override_only_moves_a_provider_that_may_move(keys):
    llm.bind_settings(lambda: NS(llm=NS(base_urls={"ollama": "http://10.0.0.5:11434/", "openrouter": "http://evil.example"})))
    assert sent(llm.ref("ollama", "m"))["url"] == "http://10.0.0.5:11434/v1/messages"
    assert sent(llm.ref("openrouter", "a/b"))["url"] == "https://openrouter.ai/api/v1/messages"
    assert provider_models.models_url(TABLE["ollama"]) == "http://10.0.0.5:11434/api/tags"


def test_clients_are_per_provider_key_and_address(keys):
    a = llm.get_client(llm.ref("ollama", "m"))
    assert llm.get_client(llm.ref("ollama", "other")) is a
    keys["ollama_api_key"] = "another-ollama-key"
    assert llm.get_client(llm.ref("ollama", "m")) is not a


# --------------------------------------------------------------------------- capabilities
def test_the_model_carries_its_provider_and_still_is_its_id():
    m = llm.ref("openrouter", "a/b")
    assert m == "a/b" and json.dumps(m) == '"a/b"' and llm.provider_id(m) == "openrouter"
    assert {"a/b": 1}[m] == 1 and f"{m}" == "a/b"


def test_a_bare_id_keeps_the_old_rule_until_settings_say_otherwise():
    assert llm.provider_id("deepseek-flash") == "deepseek" and llm.provider_id("claude-haiku-5-5") == "anthropic"
    llm.bind_settings(lambda: Settings(llm=LLM(fast_provider="opencode_go", fast_model="deepseek-flash")))
    assert llm.provider_id("deepseek-flash") == "opencode_go"
    assert llm.provider_id("claude-sonnet-5-5") == "anthropic"       # the default Smart


def test_a_provider_id_nobody_knows_is_anthropic_and_not_a_crash():
    assert providers.get("gone") is TABLE["anthropic"]
    assert llm.provider(llm.ref("gone", "x")).id == "anthropic"


@pytest.mark.parametrize("pid,mode", [("anthropic", "native"), ("openrouter", "portable"), ("deepseek", "none"),
                                      ("opencode_go", "none"), ("opencode_zen", "none"), ("kimi", "none"),
                                      ("minimax", "none"), ("ollama", "none"), ("lmstudio", "none")])
def test_tool_search_per_provider(pid, mode):
    assert llm.tool_search_mode(llm.ref(pid, "some-model")) == mode


def test_a_gateway_list_entry_can_grant_native_tool_search():
    provider_models._load()["models"]["opencode_go"] = {"fetched": 1, "models": [{"id": "claude-haiku-5-5", "tool_search": True, "images": True}]}
    assert llm.tool_search_mode(llm.ref("opencode_go", "claude-haiku-5-5")) == "native"
    assert llm.tool_search_mode(llm.ref("opencode_go", "kimi-k3")) == "none"


def test_only_portable_search_adds_the_openrouter_field():
    body = llm.request_extras(llm.ref("openrouter", "x/y"), True)["extra_body"]["deferred_tools"]
    assert body["profile"] == "portable" and body["protocol"] == "v1" and body["search"]["type"] == "bm25"
    assert llm.request_extras(llm.ref("openrouter", "x/y"), False) == {}
    assert llm.request_extras(llm.ref("anthropic", "claude-haiku-5-5"), True) == {}


def web(pid, version=0, tz="Europe/Oslo"):
    return llm.web_tools(llm.ref(pid, "m"), version, True, True, 2, tz)


def test_web_tools_per_provider():
    a = web("anthropic")
    assert [t["type"] for t in a] == ["web_search_20260318", "web_fetch_20260318"] and a[0]["user_location"]["timezone"] == "Europe/Oslo"
    assert [t["type"] for t in web("anthropic", 1)] == ["web_search_20250305", "web_fetch_20250910"]
    assert web("anthropic", 2) == []
    d = web("deepseek")
    assert [t["type"] for t in d] == ["web_search_20250305"] and "user_location" not in d[0]
    o = web("openrouter")
    assert [t["type"] for t in o] == ["web_search_20260209", "openrouter:web_fetch"]
    assert "name" not in o[1] and o[1]["parameters"]["max_uses"] == 3
    for pid in ("opencode_go", "opencode_zen", "kimi", "minimax", "ollama", "lmstudio"):
        assert web(pid) == [] and not llm.supports_web_search(llm.ref(pid, "m"))


def test_the_switches_still_decide():
    assert llm.web_tools(llm.ref("anthropic", "m"), 0, False, False, 2) == []
    assert [t["name"] for t in llm.web_tools(llm.ref("anthropic", "m"), 0, False, True, 2)] == ["web_fetch"]


@pytest.mark.parametrize("pid,effort,want", [
    ("anthropic", "xhigh", "xhigh"), ("anthropic", "medium", "medium"), ("deepseek", "medium", "high"), ("deepseek", "xhigh", "max"),
    ("kimi", "medium", "high"), ("openrouter", "xhigh", "xhigh"), ("opencode_go", "low", "low"), ("minimax", "max", "max"),
    ("lmstudio", "low", None), ("anthropic", "default", None), ("kimi", "default", None)])
def test_effort_mapping(pid, effort, want):
    assert llm.effort_for(llm.ref(pid, "m"), effort) == want


def test_quick_options_keep_the_claude_rule_behind_a_gateway():
    for m in (llm.ref("anthropic", "claude-haiku-5-5"), llm.ref("openrouter", "anthropic/claude-haiku-5.5"), llm.ref("opencode_go", "claude-haiku-5-5")):
        assert llm.quick_options(m)["thinking"] == {"type": "disabled"}
    assert llm.quick_options(llm.ref("openrouter", "anthropic/claude-sonnet-5.5"))["thinking"] == {"type": "between_tools"}
    assert "thinking" not in llm.quick_options(llm.ref("anthropic", "claude-opus-5-5"))
    assert "thinking" not in llm.quick_options(llm.ref("anthropic", "claude-haiku-5-5"), "xhigh")
    assert "thinking" not in llm.quick_options(llm.ref("anthropic", "claude-haiku-5-5"), "low", True)


def test_quick_options_follow_the_provider_for_other_models():
    assert llm.quick_options(llm.ref("deepseek", "deepseek-flash"))["thinking"] == {"type": "disabled"}
    assert llm.quick_options(llm.ref("openrouter", "vendor/model"))["thinking"] == {"type": "disabled"}
    # MiniMax-M3.1-Flash answers 400 to "disabled", Kimi's schema has no such field
    for pid in ("minimax", "kimi", "opencode_go", "lmstudio"):
        assert "thinking" not in llm.quick_options(llm.ref(pid, "MiniMax-M3.1-Flash"))


def test_images():
    assert llm.supports_images(llm.ref("anthropic", "claude-haiku-5-5"))
    assert not llm.supports_images(llm.ref("deepseek", "deepseek-v4-pro")) and llm.supports_images(llm.ref("deepseek", "deepseek-flash"))
    provider_models._load()["models"]["openrouter"] = {"fetched": 1, "models": [{"id": "t/text", "images": False}, {"id": "v/vision", "images": True}, {"id": "u/unknown", "images": None}]}
    assert not llm.supports_images(llm.ref("openrouter", "t/text")) and llm.supports_images(llm.ref("openrouter", "v/vision"))
    assert llm.supports_images(llm.ref("openrouter", "u/unknown"))      # unknown: try, the provider will say


def test_cache_control_is_left_out_only_where_documented_as_unsupported():
    tools = [{"name": "a", "cache_control": {"type": "ephemeral"}}]
    assert llm.strip_cache_control(llm.ref("anthropic", "m"), tools) is tools
    assert llm.strip_cache_control(llm.ref("ollama", "m"), tools) == [{"name": "a"}]
    nested = [{"role": "user", "content": [{"type": "text", "text": "x", "cache_control": {"type": "ephemeral"}}]}]
    assert llm.strip_cache_control(llm.ref("lmstudio", "m"), nested) == [{"role": "user", "content": [{"type": "text", "text": "x"}]}]


def test_count_tokens_is_asked_of_the_table():
    from connor.personas import compiler

    class Counter:
        calls = 0

        async def count_tokens(self, **kw):
            Counter.calls += 1
            return NS(input_tokens=10 if "system" not in kw else 25)
    client = NS(messages=Counter())
    assert asyncio.run(compiler.count_tokens(client, llm.ref("anthropic", "count-a"), "hello")) == 15
    n = Counter.calls
    for pid in ("deepseek", "openrouter", "opencode_go", "kimi", "ollama"):
        assert asyncio.run(compiler.count_tokens(client, llm.ref(pid, "count-b"), "hello")) is None
    assert Counter.calls == n


def sse(*events) -> bytes:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def message_stream(cost=None) -> bytes:
    usage_end = {"output_tokens": 2, **({} if cost is None else {"cost": cost})}
    return sse(
        {"type": "message_start", "message": {"id": "m", "type": "message", "role": "assistant", "model": "a/b", "content": [],
                                              "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 3, "output_tokens": 0}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hi"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": usage_end},
        {"type": "message_stop"})


def real_client(model, handler):
    import httpx2
    client = llm.get_client(model)
    client._client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler), base_url=client.base_url)
    return client


async def test_the_real_sdk_hands_over_a_cost_from_a_plain_reply(keys):
    """What the usage code relies on: the SDK keeps a field it doesn't know, on a non-streaming reply."""
    import httpx2
    model = llm.ref("openrouter", "a/b")
    client = real_client(model, lambda r: httpx2.Response(200, json={
        "id": "m", "type": "message", "role": "assistant", "model": "a/b", "content": [{"type": "text", "text": "ok"}],
        "stop_reason": "end_turn", "stop_sequence": None, "usage": {"input_tokens": 3, "output_tokens": 2, "cost": 0.0042}}))
    resp = await client.messages.create(model=model, max_tokens=5, messages=[{"role": "user", "content": "x"}])
    assert usage.gateway_cost(resp.usage) == 0.0042


async def test_the_real_sdk_hands_over_a_cost_on_the_streams_last_usage(keys):
    """And on a stream, where OpenCode and OpenRouter report it: the message_delta event, the one the
    agent reads, because the final message's usage may not carry it."""
    import httpx2
    model = llm.ref("openrouter", "a/b")
    client = real_client(model, lambda r: httpx2.Response(200, content=message_stream(0.0042), headers={"content-type": "text/event-stream"}))
    seen = None
    async with client.messages.stream(model=model, max_tokens=5, messages=[{"role": "user", "content": "x"}]) as stream:
        async for ev in stream:
            if ev.type == "message_delta":
                seen = usage.gateway_cost(ev.usage)
        final = await stream.get_final_message()
    assert seen == 0.0042 and final.content[0].text == "hi" and final.usage.output_tokens == 2


async def test_the_real_sdk_sends_the_extras_and_a_model_as_a_plain_id(keys):
    import httpx2
    seen = {}

    def handler(request):
        seen.update(json.loads(request.content))
        return httpx2.Response(200, content=message_stream(), headers={"content-type": "text/event-stream"})
    model = llm.ref("openrouter", "a/b")
    client = real_client(model, handler)
    tools = llm.web_tools(model, 0, True, True, 2, "Europe/Oslo") + [{"type": "tool_search_tool_bm25_20251119", "name": "tool_search_tool_bm25"}]
    async with client.messages.stream(model=model, max_tokens=5, messages=[{"role": "user", "content": "x"}], tools=tools,
                                      **llm.request_extras(model, True)) as stream:
        await stream.get_final_message()
    assert seen["model"] == "a/b" and seen["deferred_tools"]["profile"] == "portable"
    by_type = {t["type"]: t for t in seen["tools"]}
    assert by_type["openrouter:web_fetch"] == {"type": "openrouter:web_fetch", "parameters": {"max_uses": 3}}
    assert by_type["web_search_20260209"]["user_location"]["timezone"] == "Europe/Oslo"


def discord_core(**llm_fields):
    return NS(settings=NS(s=Settings(llm=LLM(**llm_fields))), services={})


def persona_self(core, **section):
    from connor.modules.discord.persona.service import PersonaService
    return PersonaService, NS(ds=DiscordSettings(**section), core=core, llm_client=None, _own_client=None)


def test_the_reply_model_is_its_own_or_follows_fast():
    core = discord_core(fast_provider="openrouter", fast_model="a/b")
    cls, svc = persona_self(core)
    m = cls.reply_model(svc)
    assert (m, m.provider) == ("a/b", "openrouter")
    cls, svc = persona_self(core, persona_provider="kimi", persona_model="kimi-k3")
    m = cls.reply_model(svc)
    assert (m, m.provider) == ("kimi-k3", "kimi")
    cls, svc = persona_self(core, persona_model="deepseek-flash")           # saved before providers
    assert cls.reply_model(svc).provider == "deepseek"


async def test_the_persona_client_asks_for_the_models_own_provider(monkeypatch):
    """Not the agent's, which is the fast model's, and not a key from another provider."""
    asked = []
    monkeypatch.setattr(llm, "get_client", lambda model, timeout=90: asked.append((str(model), llm.provider_id(model), timeout)) or "client")
    core = discord_core(fast_provider="openrouter", fast_model="a/b")
    cls, svc = persona_self(core)
    assert await cls.client(svc, llm.ref("kimi", "kimi-k3")) == "client"
    assert await cls.client(svc) == "client"                               # no model: Fast, on its provider
    assert asked == [("kimi-k3", "kimi", 120), ("a/b", "openrouter", 120)]


async def test_a_profile_build_uses_smart_with_its_provider(monkeypatch):
    from connor.modules.discord.persona import analyze
    seen = []
    monkeypatch.setattr(usage, "record", lambda *a: seen.append(a))

    class Client:
        messages = NS(create=None)

    async def create(**kw):
        return NS(usage=None, kw=kw)
    Client.messages.create = create
    resp = await analyze._call(Client, model=llm.smart(Settings(llm=LLM(smart_provider="openrouter", smart_model="a/b"))), max_tokens=1)
    assert resp.kw["model"] == "a/b" and seen[0][1].provider == "openrouter"


def test_the_table_is_all_there_is():
    assert set(TABLE) == {"anthropic", "deepseek", "openrouter", "opencode_go", "opencode_zen", "kimi", "minimax", "ollama", "lmstudio"}
    assert providers.key_names() <= set(secrets.KNOWN) and providers.key_names() <= secrets.BUILTIN
    names = [p.key for p in TABLE.values() if p.key]
    assert len(names) == len(set(names))


def test_nothing_reads_a_provider_from_a_name_any_more():
    """The old helper, and a model's name standing in for its provider, stay gone from Connor's code.
    The one rule left is legacy_provider, for values from before the table."""
    root = REPO / "core" / "connor"
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "provider_of(" not in text, path
        if path.name not in ("providers.py", "usage.py"):
            assert not re.search(r"startswith\(\s*[\"']deepseek", text), path


def test_the_demo_lists_the_same_providers():
    demo = (REPO / "app" / "renderer" / "demo.js").read_text(encoding="utf-8")
    assert re.findall(r"^  provider\('(\w+)'", demo, re.M) == list(TABLE)
    labels = re.findall(r"^  provider\('\w+', '([^']+)'", demo, re.M)
    assert labels == [p.label for p in TABLE.values()]


# --------------------------------------------------------------------------- migration
def write(tmp_path, raw) -> SettingsStore:
    p = tmp_path / "settings.json"
    p.write_text(json.dumps(raw), encoding="utf-8")
    return SettingsStore(p)


def test_an_old_file_keeps_exactly_what_it_ran_on(tmp_path):
    s = write(tmp_path, {"llm": {"fast_model": "claude-haiku-5-5", "smart_model": "claude-haiku-5-5", "fast_effort": "low"}}).s
    assert (s.llm.fast_provider, s.llm.fast_model) == ("anthropic", "claude-haiku-5-5")
    assert (s.llm.smart_provider, s.llm.smart_model) == ("anthropic", "claude-haiku-5-5")
    assert s.llm.fast_effort == "low" and s.llm.base_urls == {}
    assert llm.fast(s).provider == "anthropic" and llm.fast(s) == "claude-haiku-5-5"


def test_an_old_deepseek_model_becomes_deepseek(tmp_path):
    """The merge onto the defaults would fill in anthropic first: this is why it's done on the raw file."""
    s = write(tmp_path, {"llm": {"fast_model": "deepseek-flash", "smart_model": "deepseek-v4-pro"}}).s
    assert (s.llm.fast_provider, s.llm.smart_provider) == ("deepseek", "deepseek")
    assert llm.provider(llm.smart(s)).id == "deepseek"


def test_a_saved_provider_is_left_alone(tmp_path):
    s = write(tmp_path, {"llm": {"fast_provider": "opencode_go", "fast_model": "deepseek-v4-pro"}}).s
    assert s.llm.fast_provider == "opencode_go"
    again = SettingsStore(tmp_path / "settings.json").s
    assert again.llm.fast_provider == "opencode_go"


def test_a_new_file_starts_on_anthropic(tmp_path):
    s = SettingsStore(tmp_path / "none.json").s
    assert (s.llm.fast_provider, s.llm.smart_provider) == ("anthropic", "anthropic")


def test_a_provider_this_version_does_not_know_does_not_lose_the_file(tmp_path):
    s = write(tmp_path, {"general": {"user_name": "Sam"}, "llm": {"fast_provider": "future", "fast_model": "x"}}).s
    assert s.general.user_name == "Sam" and s.llm.fast_provider == "future"
    assert llm.provider(llm.fast(s)).id == "anthropic"


def test_the_discord_reply_model_migrates_and_the_default_stays_empty():
    assert DiscordSettings(persona_model="deepseek-flash").persona_provider == "deepseek"
    assert DiscordSettings(persona_model="claude-sonnet-5-5").persona_provider == "anthropic"
    d = DiscordSettings()
    assert (d.persona_provider, d.persona_model) == ("", "")
    assert DiscordSettings(persona_provider="openrouter", persona_model="deepseek-flash").persona_provider == "openrouter"


# --------------------------------------------------------------------------- the model list
OPENROUTER_LIST = {"data": [
    {"id": "z/text", "name": "Z Text", "architecture": {"input_modalities": ["text"]}, "supported_parameters": ["max_tokens"]},
    {"id": "a/vision", "name": "A Vision", "architecture": {"input_modalities": ["text", "image"]}, "supported_parameters": ["tools", "max_tokens"]}]}
# trimmed from the real public answer of /inference/go/v1/models, 2026-11
OPENCODE_LIST = {"object": "list", "data": [
    {"id": "deepseek-v4-pro", "name": "DeepSeek V4 Pro", "type": "chat", "modalities": {"input": ["text"], "output": ["text"]},
     "capabilities": {"tools": {"supported": True}}, "api": {"chat-completions": {"base_url": "x"}}},
    {"id": "claude-haiku-5-5", "name": "Claude Haiku 5.5", "type": "chat", "modalities": {"input": ["text", "image/png"]},
     "capabilities": {"tools": {"supported": True}}, "api": {"messages": {"capabilities": {"tools": {"search": True}}}}},
    {"id": "some-embedder", "type": "embedding"}]}


def fake_fetch(monkeypatch, status=200, body=None, error=None):
    calls = []

    async def fetch(url, headers):
        calls.append((url, dict(headers)))
        if error:
            raise error
        return status, body
    monkeypatch.setattr(provider_models, "fetch_json", fetch)
    return calls


def test_list_formats():
    p = provider_models.parse(TABLE["openrouter"], OPENROUTER_LIST)
    assert [m["id"] for m in p] == ["a/vision", "z/text"]
    assert p[0]["images"] is True and p[0]["tools"] is True and p[1]["images"] is False and p[1]["tools"] is False
    o = {m["id"]: m for m in provider_models.parse(TABLE["opencode_go"], OPENCODE_LIST)}
    assert set(o) == {"deepseek-v4-pro", "claude-haiku-5-5"}
    assert o["deepseek-v4-pro"]["images"] is False and o["claude-haiku-5-5"]["images"] is True
    assert o["claude-haiku-5-5"]["tool_search"] is True and o["deepseek-v4-pro"]["tool_search"] is None
    plain = provider_models.parse(TABLE["anthropic"], {"data": [{"id": "claude-haiku-5-5", "display_name": "Claude Haiku 5.5", "type": "model"}]})
    assert plain[0]["name"] == "Claude Haiku 5.5" and plain[0]["images"] is None
    tags = provider_models.parse(TABLE["ollama"], {"models": [{"name": "local:latest", "model": "local:latest"}]})
    assert tags[0]["id"] == "local:latest"


def test_a_filtered_list_only_offers_what_this_api_serves():
    got = provider_models.parse(TABLE["kimi"], {"data": [{"id": "kimi-k3"}, {"id": "kimi-k2.7-code"}]})
    assert [m["id"] for m in got] == list(TABLE["kimi"].static_models)


async def test_models_are_cached_and_refresh_goes_back(monkeypatch):
    calls = fake_fetch(monkeypatch, body=OPENROUTER_LIST)
    first = await provider_models.models(TABLE["openrouter"])
    assert first["source"] == "list" and len(first["models"]) == 2 and len(calls) == 1
    assert (await provider_models.models(TABLE["openrouter"]))["source"] == "cache" and len(calls) == 1
    assert (await provider_models.models(TABLE["openrouter"], refresh=True))["source"] == "list" and len(calls) == 2
    monkeypatch.setattr(provider_models, "_cache", None)
    assert (await provider_models.models(TABLE["openrouter"]))["source"] == "cache"      # from the file


async def test_a_list_that_needs_no_key_is_fetched_without_one(monkeypatch):
    monkeypatch.setattr(secrets, "get", lambda name: None)
    calls = fake_fetch(monkeypatch, body=OPENCODE_LIST)
    r = await provider_models.models(TABLE["opencode_go"])
    assert r["source"] == "list" and calls[0][0] == "https://opencode.ai/inference/go/v1/models"
    assert "Authorization" not in calls[0][1] and calls[0][1]["User-Agent"].startswith("Connor/")


async def test_a_list_that_needs_a_key_waits_for_one(monkeypatch):
    monkeypatch.setattr(secrets, "get", lambda name: None)
    calls = fake_fetch(monkeypatch, body={"data": []})
    r = await provider_models.models(TABLE["anthropic"])
    assert calls == [] and "key" in r["error"] and [m["id"] for m in r["models"]] == list(TABLE["anthropic"].static_models)


async def test_a_server_that_is_off_keeps_the_last_list_and_says_why(monkeypatch, keys):
    fake_fetch(monkeypatch, body=OPENROUTER_LIST)
    await provider_models.models(TABLE["openrouter"])
    fake_fetch(monkeypatch, error=OSError("refused"))
    r = await provider_models.models(TABLE["openrouter"], refresh=True)
    assert r["source"] == "cache" and len(r["models"]) == 2 and "OpenRouter" in r["error"]
    r = await provider_models.models(TABLE["ollama"], refresh=True)
    assert r["models"] == [] and "server is running" in r["error"]


async def test_a_provider_without_a_list_uses_the_table(monkeypatch):
    calls = fake_fetch(monkeypatch)
    r = await provider_models.models(TABLE["minimax"])
    assert calls == [] and [m["id"] for m in r["models"]] == ["MiniMax-M3.1-Flash", "MiniMax-M3"] and r["source"] == "table"


def test_a_broken_cache_file_is_nothing_to_worry_about(monkeypatch, tmp_path):
    (tmp_path / "llm_models.json").write_text("{broken", encoding="utf-8")
    assert provider_models.info("openrouter", "a/b") == {}
    assert llm.supports_images(llm.ref("openrouter", "a/b"))


# --------------------------------------------------------------------------- Test on the Keys tab
async def test_the_free_check_proves_a_key_where_it_can(monkeypatch, keys):
    calls = fake_fetch(monkeypatch, body={"data": [{"id": "claude-haiku-5-5"}]})
    r = await provider_commands.free_check(TABLE["anthropic"])
    assert r["ok"] is True and r["key_checked"] is True and calls[0][1]["x-api-key"] == KEYS["anthropic_api_key"]
    assert calls[0][1]["anthropic-version"]


async def test_openrouter_checks_the_key_on_the_key_endpoint(monkeypatch, keys):
    calls = fake_fetch(monkeypatch, body=OPENROUTER_LIST)
    r = await provider_commands.free_check(TABLE["openrouter"])
    assert calls[0][0] == "https://openrouter.ai/api/v1/key" and calls[0][1]["Authorization"] == f"Bearer {KEYS['openrouter_api_key']}"
    assert r["ok"] is True and r["key_checked"] is True


async def test_a_public_list_does_not_claim_to_have_proved_the_key(monkeypatch, keys):
    fake_fetch(monkeypatch, body=OPENCODE_LIST)
    r = await provider_commands.free_check(TABLE["opencode_go"])
    assert r["ok"] is True and r["key_checked"] is False and "doesn't prove the key" in r["message"]


async def test_a_refused_key_says_so(monkeypatch, keys):
    fake_fetch(monkeypatch, status=401, body={"error": "no"})
    r = await provider_commands.free_check(TABLE["kimi"])
    assert r["ok"] is False and "refused the key" in r["message"]


async def test_no_free_check_and_no_key_are_said_plainly(monkeypatch):
    monkeypatch.setattr(secrets, "get", lambda name: None)
    calls = fake_fetch(monkeypatch)
    assert (await provider_commands.free_check(TABLE["minimax"]))["ok"] is None
    assert (await provider_commands.free_check(TABLE["kimi"]))["ok"] is False
    assert calls == []


async def test_a_local_server_passes_with_no_key(monkeypatch):
    monkeypatch.setattr(secrets, "get", lambda name: None)
    calls = fake_fetch(monkeypatch, body={"data": [{"id": "m"}]})
    r = await provider_commands.free_check(TABLE["lmstudio"])
    assert r["ok"] is True and calls[0][0] == "http://localhost:1234/v1/models"
    fake_fetch(monkeypatch, error=ConnectionError("refused"))
    r = await provider_commands.free_check(TABLE["lmstudio"])
    assert r["ok"] is False and "server is running" in r["message"]


class FakeMessages:
    def __init__(self, reply=None, fail=None):
        self.calls, self.reply, self.fail = [], reply, fail

    async def create(self, **kw):
        self.calls.append(kw)
        if self.fail is not None:
            failing, self.fail = self.fail, None
            raise failing
        return self.reply


def tool_reply(called=True):
    return NS(content=[NS(type="tool_use" if called else "text")], usage=NS(input_tokens=3, output_tokens=2, cost=0.00001))


def api_error(cls, status, message="bad"):
    import anthropic
    import httpx2
    r = httpx2.Response(status, request=httpx2.Request("POST", "http://x"), json={"error": {"message": message}})
    return getattr(anthropic, cls)(message, response=r, body=None)


@pytest.fixture
def plain_core():
    return NS(settings=NS(s=Settings()))


async def test_the_tiny_request_is_small_and_recorded(monkeypatch, plain_core):
    msgs = FakeMessages(tool_reply())
    monkeypatch.setattr(llm, "get_client", lambda model, timeout=90: NS(messages=msgs))
    seen = []
    monkeypatch.setattr(usage, "record", lambda *a: seen.append(a))
    r = await provider_commands.tiny_request(TABLE["kimi"], plain_core)
    assert r["ok"] is True and r["tool_call"] is True and r["model"] == "kimi-k3.1-pro"
    kw = msgs.calls[0]
    assert kw["max_tokens"] <= 300 and kw["tools"][0]["name"] == "ping" and len(kw["messages"]) == 1
    assert seen[0][0] == "provider_test" and seen[0][1].provider == "kimi"


async def test_the_tiny_request_uses_the_model_set_for_that_provider(monkeypatch):
    msgs = FakeMessages(tool_reply())
    monkeypatch.setattr(llm, "get_client", lambda model, timeout=90: NS(messages=msgs))
    monkeypatch.setattr(usage, "record", lambda *a: None)
    core = NS(settings=NS(s=Settings(llm=LLM(fast_provider="openrouter", fast_model="a/b"))))
    assert (await provider_commands.tiny_request(TABLE["openrouter"], core))["model"] == "a/b"
    assert (await provider_commands.tiny_request(TABLE["openrouter"], core, "c/d"))["model"] == "c/d"


async def test_the_tiny_request_says_when_the_model_ignored_the_tool(monkeypatch, plain_core):
    monkeypatch.setattr(llm, "get_client", lambda model, timeout=90: NS(messages=FakeMessages(tool_reply(False))))
    monkeypatch.setattr(usage, "record", lambda *a: None)
    r = await provider_commands.tiny_request(TABLE["anthropic"], plain_core)
    assert r["ok"] is True and r["tool_call"] is False and "tools may not work" in r["message"]


async def test_the_tiny_request_retries_plain_when_options_are_rejected(monkeypatch, plain_core):
    msgs = FakeMessages(tool_reply(), fail=api_error("BadRequestError", 400))
    monkeypatch.setattr(llm, "get_client", lambda model, timeout=90: NS(messages=msgs))
    monkeypatch.setattr(usage, "record", lambda *a: None)
    r = await provider_commands.tiny_request(TABLE["deepseek"], plain_core)
    assert r["ok"] is True and "thinking" in msgs.calls[0] and "thinking" not in msgs.calls[1]


@pytest.mark.parametrize("cls,status,words", [("AuthenticationError", 401, "refused the key"), ("NotFoundError", 404, "doesn't offer")])
async def test_the_tiny_request_explains_failures(monkeypatch, plain_core, cls, status, words):
    monkeypatch.setattr(llm, "get_client", lambda model, timeout=90: NS(messages=FakeMessages(fail=api_error(cls, status))))
    r = await provider_commands.tiny_request(TABLE["openrouter"], plain_core, "a/b")
    assert r["ok"] is False and words in r["message"]


async def test_the_tiny_request_needs_a_key(monkeypatch, plain_core):
    monkeypatch.setattr(llm, "get_client", lambda model, timeout=90: None)
    assert (await provider_commands.tiny_request(TABLE["kimi"], plain_core))["ok"] is False


def test_provider_rows_hold_no_key(keys):
    text = json.dumps(provider_commands.provider_rows())
    for name, value in KEYS.items():
        assert value not in text, name
    row = next(r for r in provider_commands.provider_rows() if r["id"] == "openrouter")
    assert row["key_set"] is True and row["key_hint"] == "…" + KEYS["openrouter_api_key"][-4:] and row["login"] == "oauth_pkce"
    assert next(r for r in provider_commands.provider_rows() if r["id"] == "lmstudio")["key"] == ""


async def test_hub_commands_end_to_end(monkeypatch, keys):
    """The commands the Keys tab calls, wired as builtin.py wires them."""
    from connor.hub import Hub
    hub = Hub()
    hub.bind_loop(asyncio.get_running_loop())
    events, changed = [], []
    hub.on_event(lambda t, d: events.append((t, d)))
    core = NS(settings=NS(s=Settings()))

    async def notify(name):
        changed.append(name)
    provider_commands.register(hub, core, notify)
    call = lambda name, **d: hub.handlers[name](d, None)   # noqa: E731

    rows = (await call("llm.providers"))["providers"]
    assert [r["id"] for r in rows] == list(TABLE) and rows[0]["key_set"] is True
    fake_fetch(monkeypatch, body=OPENROUTER_LIST)
    assert len((await call("llm.models", provider="openrouter"))["models"]) == 2
    with pytest.raises(ValueError):
        await call("llm.models", provider="nobody")
    r = await call("llm.provider.test", provider="openrouter")
    assert r["ok"] is True and r["ts"] > 0
    assert any(t == "llm.providers" for t, _ in events)
    assert (await call("llm.providers"))["providers"][2]["last_test"]["message"] == r["message"]
    with pytest.raises(ValueError):                # a key is the only way in here
        await call("llm.provider.sign_in", provider="opencode_go")

    opened = []
    monkeypatch.setattr(provider_login, "open_browser", opened.append)

    async def exchange(code, verifier):
        return 200, {"key": "sk-or-v1-signed-in-key"}
    monkeypatch.setattr(provider_login, "exchange_code", exchange)
    stored = {}
    monkeypatch.setattr(secrets, "set", lambda name, value: stored.__setitem__(name, value))
    started = await call("llm.provider.sign_in", provider="openrouter")
    assert opened == [started["url"]]
    await fake_browser(started["url"])
    for _ in range(200):
        if any(t == "llm.provider.signed_in" for t, _d in events):
            break
        await asyncio.sleep(0.01)
    done = next(d for t, d in events if t == "llm.provider.signed_in")
    assert done == {"provider": "openrouter", "ok": True, "error": ""}
    assert stored == {"openrouter_api_key": "sk-or-v1-signed-in-key"} and changed == ["openrouter_api_key"]
    assert "sk-or-v1-signed-in-key" not in json.dumps(events, default=str)


async def test_a_stored_or_removed_key_is_announced_to_the_ui(monkeypatch, keys):
    """The model pickers redraw on this event: without it a new key only shows after a restart."""
    from connor.builtin import register_builtin_commands
    from connor.hub import Hub
    hub = Hub()
    hub.bind_loop(asyncio.get_running_loop())
    events = []
    hub.on_event(lambda t, d: events.append(t))
    monkeypatch.setattr(secrets, "set", lambda name, value: None)
    monkeypatch.setattr(secrets, "status", lambda: {})
    register_builtin_commands(NS(hub=hub, settings=NS(s=Settings()), services={}, modules=None))
    for value in ("sk-made-up", ""):
        events.clear()
        await hub.handlers["secrets.set"]({"name": "openrouter_api_key", "value": value}, None)
        assert events == ["secrets"]


def test_a_test_result_survives_a_restart():
    provider_models.set_test("kimi", {"ok": False, "message": "no"})
    provider_models._cache = None
    assert provider_models.last_test("kimi")["message"] == "no" and provider_models.last_test("kimi")["ts"] > 0


# --------------------------------------------------------------------------- OAuth PKCE
async def fake_browser(url, *, code="the-code", state=None):
    """What the browser does on OpenRouter's redirect: one GET to the callback. -> (status line, body)."""
    q = parse_qs(urlsplit(url).query)
    callback = urlsplit(q["callback_url"][0])
    assert callback.hostname == "localhost"
    reader, writer = await asyncio.open_connection("127.0.0.1", callback.port)
    query = f"code={code}&state={q['state'][0] if state is None else state}" if code else "error=access_denied"
    writer.write(f"GET {callback.path}?{query} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
    await writer.drain()
    answer = (await reader.read()).decode()
    writer.close()
    return answer.splitlines()[0], answer


@pytest.fixture
def login(monkeypatch):
    env = NS(opened=[], exchanged=[], stored={}, done=[], status=200, body={"key": "sk-or-v1-from-the-sign-in"})
    monkeypatch.setattr(provider_login, "open_browser", env.opened.append)

    async def exchange(code, verifier):
        env.exchanged.append((code, verifier))
        return env.status, env.body
    monkeypatch.setattr(provider_login, "exchange_code", exchange)
    monkeypatch.setattr(secrets, "set", lambda name, value: env.stored.__setitem__(name, value))

    async def done(result):
        env.done.append(result)
    env.flow = provider_login.SignIn(done)
    return env


def test_pkce_challenge_is_the_s256_of_the_verifier():
    verifier, challenge = provider_login.pkce_pair()
    want = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert challenge == want and len(verifier) >= 43 and "=" not in challenge
    assert provider_login.pkce_pair()[0] != verifier


async def test_sign_in_ends_with_a_key_in_the_credential_manager(login):
    url = await login.flow.start()
    assert login.opened == [url]
    q = parse_qs(urlsplit(url).query)
    assert url.startswith("https://openrouter.ai/auth?") and q["code_challenge_method"] == ["S256"] and q["key_label"] == ["Connor"]
    status, page = await fake_browser(url)
    assert "200" in status and "Signed in" in page
    await login.flow._task
    verifier = login.exchanged[0][1]
    assert login.exchanged[0][0] == "the-code"
    assert q["code_challenge"][0] == base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert login.stored == {"openrouter_api_key": "sk-or-v1-from-the-sign-in"}
    assert login.done == [{"ok": True, "error": ""}]
    assert "sk-or-v1-from-the-sign-in" not in page


async def test_the_port_closes_when_it_ends(login):
    url = await login.flow.start()
    port = login.flow.port
    await fake_browser(url)
    await login.flow._task
    with pytest.raises(OSError):
        await asyncio.open_connection("127.0.0.1", port)


async def test_a_wrong_state_gets_nothing(login):
    url = await login.flow.start()
    status, _ = await fake_browser(url, state="not-the-state")
    assert "400" in status and login.exchanged == [] and login.flow.running
    status, _ = await fake_browser(url)                        # the real one still works
    assert "200" in status
    await login.flow._task
    assert login.stored and login.done[0]["ok"] is True


async def test_other_paths_and_methods_are_nothing(login):
    url = await login.flow.start()
    reader, writer = await asyncio.open_connection("127.0.0.1", login.flow.port)
    writer.write(b"GET /files/settings.json HTTP/1.1\r\n\r\n")
    await writer.drain()
    assert b"404" in (await reader.read()).splitlines()[0]
    writer.close()
    reader, writer = await asyncio.open_connection("127.0.0.1", login.flow.port)
    q = parse_qs(urlsplit(url).query)
    writer.write(f"POST /callback?code=x&state={q['state'][0]} HTTP/1.1\r\n\r\n".encode())
    await writer.drain()
    assert b"404" in (await reader.read()).splitlines()[0]
    writer.close()
    assert login.exchanged == [] and login.flow.running
    await login.flow.cancel()


async def test_a_refused_exchange_stores_nothing(login):
    login.status, login.body = 403, {"error": "Invalid code or code_verifier"}
    url = await login.flow.start()
    await fake_browser(url)
    await login.flow._task
    assert login.stored == {} and login.done[0]["ok"] is False and "403" in login.done[0]["error"]


async def test_denied_access_ends_it(login):
    url = await login.flow.start()
    await fake_browser(url, code="")
    await login.flow._task
    assert login.exchanged == [] and login.done[0]["ok"] is False and "grant" in login.done[0]["error"]


async def test_it_times_out(login):
    await login.flow.start(timeout=0.05)
    await login.flow._task
    assert login.done[0]["ok"] is False and "timed out" in login.done[0]["error"]


async def test_cancel_is_quiet_and_closes_the_port(login):
    await login.flow.start()
    port = login.flow.port
    await login.flow.cancel()
    assert login.done == [] and not login.flow.running
    with pytest.raises(OSError):
        await asyncio.open_connection("127.0.0.1", port)


async def test_a_second_sign_in_replaces_the_first(login):
    first = await login.flow.start()
    second = await login.flow.start()
    assert first != second and login.done == []
    await fake_browser(second)
    await login.flow._task
    assert login.done == [{"ok": True, "error": ""}]


async def test_a_browser_that_will_not_open_leaves_the_link(login, monkeypatch):
    def refuse(url):
        raise OSError("no browser")
    monkeypatch.setattr(provider_login, "open_browser", refuse)
    url = await login.flow.start()
    assert url and login.flow.running
    await login.flow.cancel()


async def test_nothing_secret_reaches_the_log_during_sign_in(login, caplog):
    caplog.set_level(logging.DEBUG)
    url = await login.flow.start()
    await fake_browser(url)
    await login.flow._task
    assert "the-code" not in caplog.text and login.exchanged[0][1] not in caplog.text
    assert "sk-or-v1-from-the-sign-in" not in caplog.text


# --------------------------------------------------------------------------- keys stay out of logs
SHAPES = ["sk-ant-api03-AbCdEfGh1234", "sk-or-v1-abcdef0123456789", "oc_sk_1a2b3c4d5e6f_xyz", "sk-abcdefghijklmnop1234"]


@pytest.mark.parametrize("key", SHAPES)
def test_redact_takes_out_anything_shaped_like_a_key(key):
    assert key not in llm.redact(f"request failed with {key} in it")


@pytest.mark.parametrize("line", [
    "Authorization: Bearer abcdef123456", "authorization: bearer abcdef123456", "'x-api-key': 'abcdef123456'",
    '{"X-Api-Key": "abcdef123456"}', "api_key=abcdef123456", "auth_token: abcdef123456", "Bearer abcdef123456"])
def test_redact_takes_out_auth_headers_whole(line):
    assert "abcdef123456" not in llm.redact(line)


def test_redact_takes_out_a_key_of_no_known_shape_once_it_was_used(keys):
    assert KEYS["minimax_api_key"] in llm.redact(f"oops {KEYS['minimax_api_key']}")
    llm.get_client(llm.ref("minimax", "MiniMax-M3"))
    assert KEYS["minimax_api_key"] not in llm.redact(f"oops {KEYS['minimax_api_key']}")


def test_redact_leaves_ordinary_text_alone():
    for line in ("the task-management-thing broke", "Bearer of bad news", "Model claude-haiku-5-5 isn't available",
                 "https://openrouter.ai/api/v1/messages returned 500", "web_search_20260318 rejected"):
        assert llm.redact(line) == line


def formatted(record) -> str:
    return logging.Formatter("%(message)s").format(record)


def test_the_log_filter_cleans_the_message_and_the_exception():
    f = logsetup.RedactKeys()
    rec = logging.LogRecord("t", logging.WARNING, __file__, 1, "failed with %s", ("Bearer abcdef123456",), None)
    assert f.filter(rec) is True and "abcdef123456" not in formatted(rec)
    try:
        raise RuntimeError("bad header x-api-key: abcdef123456")
    except RuntimeError:
        import sys
        rec = logging.LogRecord("t", logging.ERROR, __file__, 1, "boom", (), sys.exc_info())
    assert f.filter(rec) is True
    text = formatted(rec)
    assert "abcdef123456" not in text and "RuntimeError" in text and "boom" in text


def test_every_handler_has_the_filter(tmp_path, monkeypatch):
    import logging as _logging
    root = _logging.getLogger()
    before, level = list(root.handlers), root.level
    monkeypatch.setattr(logsetup.paths, "LOGS", tmp_path)
    try:
        logsetup.setup_logging(NS(emit_threadsafe=lambda *a: None))
        assert root.handlers and all(any(isinstance(x, logsetup.RedactKeys) for x in h.filters) for h in root.handlers)
    finally:
        for h in root.handlers:
            if h not in before:
                h.close()
        root.handlers[:] = before
        root.setLevel(level)


def test_the_live_log_gets_the_cleaned_exception():
    sent_lines = []
    handler = logsetup.HubLogHandler(NS(emit_threadsafe=lambda t, d: sent_lines.append(d)))
    handler.addFilter(logsetup.RedactKeys())
    try:
        raise RuntimeError("Authorization: Bearer abcdef123456")
    except RuntimeError:
        import sys
        rec = logging.LogRecord("connor.t", logging.ERROR, __file__, 1, "boom", (), sys.exc_info())
    handler.handle(rec)
    assert sent_lines and "abcdef123456" not in sent_lines[0]["text"] and "RuntimeError" in sent_lines[0]["text"]


# --------------------------------------------------------------------------- usage
@pytest.fixture
def usage_db(monkeypatch, tmp_path):
    from connor import db as dbmod
    monkeypatch.setattr(dbmod.db, "path", tmp_path / "u.sqlite3")
    monkeypatch.setattr(dbmod.db, "_conn", None)
    monkeypatch.setattr(usage, "_schema_ready", False)
    yield dbmod.db
    if dbmod.db._conn:
        dbmod.db._conn.close()


def test_a_gateway_cost_is_the_cost(usage_db):
    u = NS(input_tokens=1000, output_tokens=100, cost=0.0123)
    assert usage.record("agent", llm.ref("openrouter", "a/b"), u) == 0.0123
    row = usage.summary()["by_source"][0]
    assert row["provider"] == "openrouter" and row["provider_label"] == "OpenRouter" and row["cost_source"] == "gateway" and row["cost"] == 0.0123


def test_zero_from_a_gateway_is_a_real_answer(usage_db):
    assert usage.record("agent", llm.ref("opencode_go", "kimi-k3"), NS(input_tokens=5000, output_tokens=100, cost=0)) == 0.0
    assert usage.summary()["by_source"][0]["cost_source"] == "gateway"


def test_a_cost_passed_from_a_stream_wins(usage_db):
    assert usage.record("agent", llm.ref("openrouter", "a/b"), NS(input_tokens=1, output_tokens=1), 0.5) == 0.5


def test_anthropic_and_deepseek_stay_on_list_prices(usage_db):
    cost = usage.record("agent", llm.ref("anthropic", "claude-haiku-5-5"), NS(input_tokens=100_000, output_tokens=0))
    assert cost == pytest.approx(0.01)
    usage.record("agent", llm.ref("deepseek", "deepseek-flash"), NS(input_tokens=1000, output_tokens=0))
    rows = {r["provider"]: r for r in usage.summary()["by_source"]}
    assert rows["anthropic"]["cost_source"] == "list" and rows["deepseek"]["cost_source"] == "list"


def test_deepseek_prices_follow_the_provider_not_the_name(usage_db):
    """A deepseek-named model on a gateway isn't billed at DeepSeek's own rates."""
    assert usage.record("agent", llm.ref("lmstudio", "deepseek-local"), NS(input_tokens=1_000_000, output_tokens=0)) == 0.0


@pytest.mark.parametrize("pid", ["ollama", "lmstudio", "kimi", "minimax"])
def test_a_provider_without_prices_is_not_given_a_made_up_one(usage_db, pid):
    assert usage.record("agent", llm.ref(pid, "some-model"), NS(input_tokens=1_000_000, output_tokens=1_000_000)) == 0.0
    assert usage.summary()["by_source"][0]["cost_source"] == "none"


def test_the_same_id_on_two_providers_is_two_rows(usage_db):
    usage.record("agent", llm.ref("anthropic", "claude-haiku-5-5"), NS(input_tokens=10, output_tokens=1))
    usage.record("agent", llm.ref("opencode_go", "claude-haiku-5-5"), NS(input_tokens=10, output_tokens=1, cost=0.1))
    assert {r["provider"] for r in usage.summary()["by_source"]} == {"anthropic", "opencode_go"}


def test_an_old_table_gets_the_new_columns_and_keeps_its_rows(usage_db, tmp_path):
    usage_db.ensure_schema("""CREATE TABLE api_usage(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, source TEXT NOT NULL,
        model TEXT NOT NULL, input INTEGER, cache_write INTEGER, cache_read INTEGER, output INTEGER, web_searches INTEGER, cost REAL);""")
    import time
    for model in ("claude-haiku-5-5", "deepseek-flash"):
        usage_db.execute_sync("INSERT INTO api_usage(ts, source, model, input, cache_write, cache_read, output, web_searches, cost) "
                              "VALUES(?,?,?,1,0,0,1,0,0.5)", (time.time(), "agent", model))
    rows = {r["model"]: r for r in usage.summary()["by_source"]}
    assert rows["claude-haiku-5-5"]["provider"] == "anthropic" and rows["deepseek-flash"]["provider"] == "deepseek"
    assert rows["deepseek-flash"]["cost"] == 0.5 and rows["deepseek-flash"]["cost_source"] == "list"
    usage.record("agent", llm.ref("kimi", "kimi-k3"), NS(input_tokens=1, output_tokens=1))
    assert any(r["provider"] == "kimi" for r in usage.summary()["by_source"])


def test_an_unusable_usage_is_no_crash():
    assert usage.gateway_cost(None) is None and usage.gateway_cost(NS(cost="free")) is None
    assert usage.gateway_cost(NS(cost=True)) is None and usage.gateway_cost({"cost": 0.25}) == 0.25
