"""Key slots follow their owners: removed servers/agents drop their slots; values nothing uses any
more show as 'no longer used' and can be removed (never set)."""
import pytest

from connor import secrets as S


@pytest.fixture
def store(monkeypatch):
    vals: dict[str, str] = {}
    monkeypatch.setattr(S, "get", lambda n: vals.get(n))
    monkeypatch.setattr(S, "stored_names", lambda: list(vals))

    class KR:
        @staticmethod
        def set_password(svc, n, v):
            vals[n] = v

        @staticmethod
        def delete_password(svc, n):
            vals.pop(n, None)
    monkeypatch.setattr(S.keyring, "set_password", KR.set_password)
    monkeypatch.setattr(S.keyring, "delete_password", KR.delete_password)
    monkeypatch.setattr(S, "KNOWN", dict(S.KNOWN))
    monkeypatch.setattr(S, "OWNERS", {})
    return vals


def test_sync_owned_registers_and_prunes(store):
    assert S.sync_owned("mod", {"srv_a_token": "A token", "srv_b_token": "B token"})
    S.set("srv_b_token", "secret-value-1234")
    assert not S.sync_owned("mod", {"srv_a_token": "A token", "srv_b_token": "B token"})   # unchanged
    assert S.sync_owned("mod", {"srv_a_token": "A token"})                                  # B removed
    st = S.status()
    assert st["srv_a_token"]["set"] is False and st["srv_a_token"]["module"] == "mod"
    assert st["srv_b_token"] == {"label": "No longer used", "set": True, "hint": "…1234", "leftover": True}


def test_unset_slot_of_a_removed_server_disappears(store):
    S.sync_owned("mod", {"gone_token": "Gone"})
    S.sync_owned("mod", {})
    assert "gone_token" not in S.status()


def test_leftover_can_be_removed_but_not_set(store):
    store["old_token"] = "x" * 12
    with pytest.raises(KeyError):
        S.set("old_token", "new value")
    S.set("old_token", None)
    assert "old_token" not in store and "old_token" not in S.status()


def test_builtin_and_other_owners_are_kept(store):
    S.sync_owned("a", {"shared_one": "A"})
    S.sync_owned("b", {"other": "B"})
    S.sync_owned("a", {})
    assert "other" in S.KNOWN and "anthropic_api_key" in S.KNOWN
    S.unregister("anthropic_api_key")
    assert "anthropic_api_key" in S.KNOWN


def test_coding_agent_env_secrets_are_listed():
    from connor.modules.coding_agent.module import _sync_secrets
    from connor.modules.coding_agent.settings import CodingAgentSettings
    cfg = CodingAgentSettings.model_validate({"agents": [
        {"name": "Agent", "command": "agent.exe", "env": {"API_TOKEN": "secret:agent_api_token", "MODE": "x"}}]})
    try:
        _sync_secrets(cfg)
        assert S.OWNERS.get("agent_api_token") == "coding_agent" and "MODE" not in S.KNOWN
        _sync_secrets(CodingAgentSettings())
        assert "agent_api_token" not in S.KNOWN
    finally:
        S.prune("coding_agent", frozenset())
