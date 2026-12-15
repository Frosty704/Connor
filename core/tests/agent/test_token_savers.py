"""Token savers: the rolling cache breakpoint on the newest message, compact JSON in MCP results,
the user's per-server notes in the prompt, and tool inputs kept in the chat log."""
import json

from connor.agent.service import _cache_tail
from connor.modules.mcp_servers.service import compact_json, to_result


def test_cache_tail_marks_only_a_copy_of_the_newest_user_message():
    tool_results = {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "content": "x"},
                                                {"type": "tool_result", "tool_use_id": "b", "content": "y"}]}
    msgs = [{"role": "user", "content": [{"type": "text", "text": "hi"}]},
            {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}, tool_results]
    out = _cache_tail(msgs)
    assert out[-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in out[-1]["content"][0]
    assert "cache_control" not in tool_results["content"][-1]          # stored turn untouched
    assert out[:2] == msgs[:2]
    assert sum(json.dumps(m).count("cache_control") for m in out) == 1


def test_cache_tail_leaves_other_shapes_alone():
    assert _cache_tail([]) == []
    plain = [{"role": "user", "content": "just a string"}]
    assert _cache_tail(plain) is plain
    asst = [{"role": "assistant", "content": [{"type": "text", "text": "x"}]}]
    assert _cache_tail(asst) is asst


def test_compact_json_keeps_the_data_and_drops_the_whitespace():
    pretty = json.dumps({"worlds": [{"id": "w1", "name": "Café Roof"}], "total": 1}, indent=2)
    small = compact_json(pretty)
    assert json.loads(small) == json.loads(pretty) and len(small) < len(pretty) * 0.75
    assert "Café" in small                                                # not ascii-escaped
    assert compact_json("plain text {not json}") == "plain text {not json}"
    assert compact_json("{broken: json") == "{broken: json"
    r = to_result([{"type": "text", "text": pretty}], False, 20000)
    assert r.blocks[0]["text"] == small


def test_notes_reach_the_prompt_only_while_connected():
    from connor.modules.mcp_servers.service import MCPServersService, ServerConn
    from connor.modules.mcp_servers.settings import MCPServer
    svc = MCPServersService.__new__(MCPServersService)
    cfg = MCPServer.model_validate({"name": "notes_srv", "url": "http://127.0.0.1:9/mcp",
                                    "notes": "Use type 'private' for invite-only rooms."})
    conn = ServerConn(cfg, None)
    svc.conns = {"notes_srv": conn}
    svc.attached = lambda: []
    conn.state = "connecting"
    assert svc.prompts() == []
    conn.state = "connected"
    p = svc.prompts()
    assert len(p) == 1 and "notes_srv" in p[0] and "invite-only" in p[0]
    assert cfg.connection_key() == MCPServer.model_validate({**cfg.model_dump(), "notes": "other"}).connection_key()


async def test_tool_input_is_kept_in_the_chat_log(monkeypatch):
    from connor.agent import history
    rows = []

    async def log_row(turn_id, role, text, meta, conv="general"):
        rows.append((role, text, meta))
    monkeypatch.setattr(history, "log_row", log_row)
    await history.record_event("chat.tool", {"turn_id": "t", "tool_id": "x", "name": "make_thing", "status": "error",
                                         "summary": "400", "ms": 3, "input": {"kind": "room", "size": 2}})
    await history.record_event("chat.tool", {"turn_id": "t", "tool_id": "y", "name": "big", "status": "done",
                                         "summary": "", "input": {"text": "z" * 5000}})
    assert rows[0][2]["input"] == {"kind": "room", "size": 2}
    assert len(rows[1][2]["input"]["_truncated"]) == 800
