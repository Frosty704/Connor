"""API cost tracking."""
from types import SimpleNamespace as NS

import pytest

from connor import db as dbmod
from connor import usage
from connor.modules.discord.persona.generate import request_options


@pytest.fixture
def tmpdb(tmp_path, monkeypatch):
    monkeypatch.setattr(dbmod.db, "path", tmp_path / "u.sqlite3")
    monkeypatch.setattr(dbmod.db, "_conn", None)
    monkeypatch.setattr(usage, "_schema_ready", False)
    yield
    dbmod.db._conn and dbmod.db._conn.close()
    dbmod.db._conn = None


def test_cost_of_haiku_and_sonnet():
    u = NS(input_tokens=1_000_000, cache_creation_input_tokens=0, cache_read_input_tokens=1_000_000,
           output_tokens=1_000_000, server_tool_use=NS(web_search_requests=2))
    c, t = usage.cost_of("claude-haiku-5-5", NS(**{**u.__dict__, "input_tokens": 50_000,
                                                    "cache_read_input_tokens": 0, "output_tokens": 0,
                                                    "server_tool_use": None}))
    assert c == pytest.approx(0.005)
    c, t = usage.cost_of("claude-sonnet-5-5", u)
    assert c == pytest.approx(2.0 + 0.10 + 10.0 + 0.02)
    assert t["web_searches"] == 2


def test_haiku_long_prompt_tier():
    c, _ = usage.cost_of("claude-haiku-5-5", {"input_tokens": 150_000, "output_tokens": 0})
    assert c == pytest.approx(150_000 * 0.50 / 1e6)


def test_record_and_summary(tmpdb):
    usage.record("agent", "claude-haiku-5-5", {"input_tokens": 1000, "output_tokens": 100})
    usage.record("persona_reply", "claude-haiku-5-5", {"input_tokens": 2000, "output_tokens": 50})
    s = usage.summary(30)
    assert s["today"]["calls"] == 2
    assert {r["source"] for r in s["by_source"]} == {"agent", "persona_reply"}
    assert s["month"]["cost"] > 0
    assert s["priced_providers"] == list(usage.PRICED_PROVIDERS) and "anthropic" in s["priced_providers"]


def test_persona_request_options():
    assert request_options("claude-haiku-5-5", "low", False) == {
        "output_config": {"effort": "low"}, "thinking": {"type": "disabled"}}
    assert request_options("claude-sonnet-5-5", "default", False) == {"thinking": {"type": "between_tools"}}
    assert request_options("claude-haiku-5-5", "default", True) == {}
