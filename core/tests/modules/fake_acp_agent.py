"""A scripted Agent Client Protocol agent for the tests (newline-delimited JSON-RPC on stdio).

    python fake_acp_agent.py [--auth-required] [--no-load] [--crash-on-start]

Every message it receives is appended (one JSON per line) to $FAKE_ACP_LOG when set. What a
prompt does depends on a keyword in its text:

  simple    plan, a thought, a read tool call, message chunks -> end_turn
  edit      an edit tool call + session/request_permission (allow_once / allow_always / reject_once);
            reports the chosen option in its message
  read      a read tool call that asks permission (for the allow_reads policy)
  question  ends its turn with a question
  slow      streams, then waits for session/cancel -> stopReason "cancelled"
  crash     exits with code 3 in the middle of the turn
  refuse    stopReason "refusal"
  whoami    replies with the session's model and effort
  anything else: "You said: <text>." (follow-ups)

Hermes's shape, checked first because a prompt may start with Connor's own preamble:

  /tools    the tool list from $FAKE_TOOLS, answered like Hermes (no model turn)
  hx-reply  the reply doubled after a tool call, plus the runtime footer
  hx-perm   Hermes's permission options; reports the option it got
  hx-slow   waits for session/cancel -> stopReason "cancelled"
  hx-crash  exits with code 3 in the middle of the turn
  hx-lost   the gateway lost the turn: -32603 with the unknown_execution text in `data`
  hx-late   ends its turn, then sends one more message outside any turn

--usage adds a cumulative `usage` to every prompt result; --no-delete leaves out session/delete.

--hermes-models answers like Hermes's gateway about models (acp_adapter/gateway_server.py): ids with
the provider, a permission request for a guarded pick, an error for a declined one, and:

  hx-hold   a running turn that takes one pick: it lands when the turn ends. An unguarded one sends
            config_option_update before the turn's result; a guarded one asks after the result,
            with no turn running, and answers in the transcript
  hx-model  replies with the session's model

$FAKE_MODELS_GONE takes values off the list; $FAKE_REFUSE_PICK refuses a held pick at the boundary;
$FAKE_HOLD_PAUSE is how long the held turn goes on after the pick.
"""
from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time

ARGS = sys.argv[1:]
LOG = os.environ.get("FAKE_ACP_LOG")
inbox: "queue.Queue[dict | None]" = queue.Queue()
sessions: dict[str, str] = {}
ids = iter(range(1000, 100000))
config: dict[str, dict] = {}      # session -> {"model": .., "effort": ..}
deleted: list[str] = []
MODELS = [{"value": "acme/small", "name": "acme/Small 2"}, {"value": "acme/large", "name": "acme/Large 3"}]
EFFORTS = {"acme/small": ["low", "default"], "acme/large": ["low", "medium", "high", "max", "default"]}


def options(sid: str) -> list[dict]:
    c = config[sid]
    return [{"id": "model", "name": "Model", "category": "model", "type": "select", "currentValue": c["model"],
             "options": MODELS},
            {"id": "effort", "name": "Effort", "category": "thought_level", "type": "select",
             "currentValue": c["effort"], "options": [{"value": e, "name": e.title()} for e in EFFORTS[c["model"]]]},
            {"id": "mode", "name": "Session Mode", "category": "mode", "type": "select", "currentValue": "build",
             "options": [{"value": "build", "name": "Build"}, {"value": "plan", "name": "Plan"}]}]


def log(msg: dict) -> None:
    if LOG:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(msg) + "\n")


def send(msg: dict) -> None:
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def reader() -> None:
    for raw in sys.stdin:
        raw = raw.strip()
        if raw:
            m = json.loads(raw)
            log(m)
            inbox.put(m)
    inbox.put(None)


def update(sid: str, **u) -> None:
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": u}})


def chunk(sid: str, text: str, mid: str = "m1") -> None:
    update(sid, sessionUpdate="agent_message_chunk", messageId=mid, content={"type": "text", "text": text})


pending: list[dict] = []          # messages read while waiting for something else


def wait_for(pred, timeout: float = 30.0) -> dict | None:
    end = time.time() + timeout
    for i, m in enumerate(pending):
        if pred(m):
            return pending.pop(i)
    while time.time() < end:
        try:
            m = inbox.get(timeout=0.1)
        except queue.Empty:
            continue
        if m is None:
            sys.exit(0)
        if pred(m):
            return m
        pending.append(m)
    return None


def ask(sid: str, tool: dict, options: list[dict]) -> str:
    rid = next(ids)
    send({"jsonrpc": "2.0", "id": rid, "method": "session/request_permission",
          "params": {"sessionId": sid, "toolCall": tool, "options": options}})
    r = wait_for(lambda m: m.get("id") == rid and "method" not in m, 60)
    out = ((r or {}).get("result") or {}).get("outcome") or {}
    return out.get("optionId") if out.get("outcome") == "selected" else "cancelled"


OPTIONS = [{"optionId": "once", "name": "Allow once", "kind": "allow_once"},
           {"optionId": "always", "name": "Always allow edits in this session", "kind": "allow_always"},
           {"optionId": "no", "name": "Reject", "kind": "reject_once"}]


HERMES_OPTIONS = [{"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"},
                  {"optionId": "allow_session", "name": "Allow for session", "kind": "allow_always"},
                  {"optionId": "allow_always", "name": "Allow always", "kind": "allow_always"},
                  {"optionId": "deny", "name": "Deny", "kind": "reject_once"}]
turns = [0]
HM = "--hermes-models" in ARGS
HM_DEFAULT = "acme:meridian-2"
HM_MODELS = [("acme:meridian-2", "Acme · meridian-2"), ("acme:meridian-3", "Acme · meridian-3"),
             ("acme:quartz-5", "Acme · quartz-5"), ("bolt:quartz-5", "Bolt · quartz-5"),
             ("relay:vendor/lumen-1:free", "Relay · vendor/lumen-1:free"), ("acme:pricey-9", "Acme · pricey-9"),
             ("custom:home:tiny-1", "tiny-1")]
HM_GUARDED = {"acme:pricey-9"}
held: dict[str, str] = {}         # session -> a pick waiting for the turn's end


def hm_offered() -> list[tuple[str, str]]:
    gone = os.environ.get("FAKE_MODELS_GONE", "").split(",")
    return [m for m in HM_MODELS if m[0] not in gone]


def hm_options(sid: str) -> list[dict]:
    """gateway_session_meta.config_options: the edit mode, the model, the reasoning effort."""
    return [{"id": "edit_policy", "name": "Edits", "category": "mode", "type": "select", "currentValue": "ask",
             "options": [{"value": "ask", "name": "Ask"}]},
            {"id": "model", "name": "Model", "category": "model", "type": "select", "currentValue": config[sid]["model"],
             "options": [{"value": v, "name": n} for v, n in hm_offered()]},
            {"id": "reasoning_effort", "name": "Reasoning effort", "category": "thought_level", "type": "select",
             "currentValue": "default", "options": [{"value": "default", "name": "default"}]}]


def hm_bare(value: str) -> str:
    return next((n.rsplit("· ", 1)[-1] for v, n in HM_MODELS if v == value), value)


def hm_confirm(sid: str, value: str) -> bool:
    """gateway_server._model_confirmer."""
    tool = {"toolCallId": "model-confirm-abc123", "title": f"Costly model: {hm_bare(value)}", "kind": "other",
            "status": "pending", "content": [{"type": "content", "content": {"type": "text", "text": "This one costs more."}}],
            "rawInput": {"model": hm_bare(value), "provider": value.split(":")[0], "guards": ["cost"]}}
    return ask(sid, tool, [{"optionId": "allow_once", "name": "Switch anyway", "kind": "allow_once"},
                           {"optionId": "deny", "name": "Cancel", "kind": "reject_once"}]) == "allow_once"


def hm_set(mid, p: dict, running: bool = False) -> None:
    """set_config_option -> set_session_model."""
    sid, value = p["sessionId"], p["value"]
    if value not in [v for v, _ in hm_offered()]:
        send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": "Internal error",
                                                     "data": {"details": "model_resolution_failed"}}})
    elif running:
        held[sid] = value
        chunk(sid, f"{hm_bare(value)} applies from your next message.\n", "notice")
        send({"jsonrpc": "2.0", "id": mid, "result": {"configOptions": hm_options(sid)}})
    elif value in HM_GUARDED and not hm_confirm(sid, value):
        send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": "Internal error",
                                                     "data": {"details": "model_switch_cancelled"}}})
    else:
        config[sid]["model"] = value
        send({"jsonrpc": "2.0", "id": mid, "result": {"configOptions": hm_options(sid)}})


def hm_refused(sid: str, value: str, why: str) -> None:
    chunk(sid, f"Model switch to {hm_bare(value)} was not applied ({why}); still using "
               f"{hm_bare(config[sid]['model'])} (acme).\n", "notice")


def hm_land(sid: str) -> None:
    value = held.pop(sid)
    config[sid]["model"] = value
    update(sid, sessionUpdate="config_option_update", configOptions=hm_options(sid))


def hm_boundary(sid: str) -> None:
    """After the turn's result: _confirm_deferred_pick."""
    value = held.get(sid)
    if value is None or value not in HM_GUARDED:
        return
    if not hm_confirm(sid, value):
        held.pop(sid)
        hm_refused(sid, value, "not confirmed")
        return
    hm_land(sid)
    chunk(sid, f"Model switched to: {hm_bare(value)}\nProvider: {value.split(':')[0]}\n", "notice")


class Lost(Exception):
    pass


def hermes_prompt(sid: str, text: str) -> dict | None:
    if text.strip() == "/tools":
        chunk(sid, os.environ.get("FAKE_TOOLS", "Available tools (2):\n  web: web_search, web_extract\n"), "tools")
        return {"stopReason": "end_turn"}
    turns[0] += 1
    if "hx-hold" in text:
        chunk(sid, "Working on it. ")
        m = wait_for(lambda m: m.get("method") == "session/set_config_option", 20)
        if m is not None:
            hm_set(m.get("id"), m.get("params") or {}, running=True)
            time.sleep(float(os.environ.get("FAKE_HOLD_PAUSE", "0.5")))
        chunk(sid, "The job is finished.")
        value = held.get(sid)
        if value is not None and os.environ.get("FAKE_REFUSE_PICK"):
            held.pop(sid)
            hm_refused(sid, value, "not allowed")
        elif value is not None and value not in HM_GUARDED:
            hm_land(sid)                  # before the result: this turn still ran on the old model
        return {"stopReason": "end_turn"}
    if "hx-model" in text:
        chunk(sid, f"On {config[sid]['model']}.")
        return {"stopReason": "end_turn"}
    if "hx-reply" in text:
        update(sid, sessionUpdate="tool_call", toolCallId="w1", title="web_search: batteries", kind="other", status="in_progress")
        update(sid, sessionUpdate="tool_call_update", toolCallId="w1", status="completed")
        chunk(sid, "\n\nThe answer is 42.\n\nThe answer is 42.\n\nmodel-x[1m] \u00b7 2% \u00b7 ~")
        return {"stopReason": "end_turn"}
    if "hx-perm" in text:
        tool = {"toolCallId": "p1", "title": r"Edit C:\secret\notes.txt", "kind": "edit", "status": "pending",
                "locations": [{"path": r"C:\secret\notes.txt"}]}
        rid = next(ids)
        send({"jsonrpc": "2.0", "id": rid, "method": "session/request_permission",
              "params": {"sessionId": sid, "toolCall": tool, "options": HERMES_OPTIONS}})
        r = wait_for(lambda m: m.get("id") == rid and "method" not in m, 60)
        out = ((r or {}).get("result") or {}).get("outcome") or {}
        chunk(sid, f"Permission: {out.get('optionId') if out.get('outcome') == 'selected' else 'cancelled'}.")
        return {"stopReason": "end_turn"}
    if "hx-slow" in text:
        chunk(sid, "Working on it...")
        got = wait_for(lambda m: m.get("method") == "session/cancel", 60)
        return {"stopReason": "cancelled" if got else "end_turn"}
    if "hx-crash" in text:
        os._exit(3)
    if "hx-lost" in text:
        raise Lost()
    if "hx-late" in text:
        chunk(sid, "Dispatched.")
        threading.Timer(0.2, lambda: chunk(sid, "The background job found 7.", "late")).start()
        return {"stopReason": "end_turn"}
    return None


def prompt(sid: str, text: str) -> dict:
    got = hermes_prompt(sid, text)
    if got is not None:
        return got
    if "simple" in text:
        update(sid, sessionUpdate="plan", entries=[
            {"content": "Read the code", "priority": "high", "status": "completed"},
            {"content": "Write the change", "priority": "high", "status": "in_progress"}])
        update(sid, sessionUpdate="agent_thought_chunk", content={"type": "text", "text": "Thinking about it."})
        update(sid, sessionUpdate="tool_call", toolCallId="t1", title="Read main module", kind="read",
               status="in_progress", locations=[{"path": os.path.join(sessions[sid], "src", "main.py")}])
        update(sid, sessionUpdate="tool_call_update", toolCallId="t1", status="completed")
        chunk(sid, "Done. I updated the greeting ")
        chunk(sid, f"in {os.path.join(sessions[sid], 'src', 'main.py')} and ran the tests.")
        return {"stopReason": "end_turn"}
    if "edit" in text:
        files = [os.path.join(sessions[sid], "a.py"), os.path.join(sessions[sid], "b.py")]
        tool = {"toolCallId": "e1", "title": "Edit two files", "kind": "edit", "status": "pending",
                "locations": [{"path": f} for f in files]}
        update(sid, sessionUpdate="tool_call", **tool)
        choice = ask(sid, {"toolCallId": "e1"}, OPTIONS)
        if choice in ("once", "always"):
            update(sid, sessionUpdate="tool_call_update", toolCallId="e1", status="completed",
                   content=[{"type": "diff", "path": files[0], "oldText": "a", "newText": "b"}])
        else:
            update(sid, sessionUpdate="tool_call_update", toolCallId="e1", status="failed")
        chunk(sid, f"Permission: {choice}.")
        return {"stopReason": "cancelled" if choice == "cancelled" else "end_turn"}
    if "read" in text:
        update(sid, sessionUpdate="tool_call", toolCallId="r1", title="Read config", kind="read", status="pending")
        choice = ask(sid, {"toolCallId": "r1"}, OPTIONS)
        chunk(sid, f"Permission: {choice}.")
        return {"stopReason": "end_turn"}
    if "question" in text:
        chunk(sid, "I found two ways to do this. Should I also update the tests?")
        return {"stopReason": "end_turn"}
    if "slow" in text:
        chunk(sid, "Working on it...")
        update(sid, sessionUpdate="tool_call", toolCallId="s1", title="Run tests", kind="execute", status="in_progress",
               rawInput={"command": "pytest -q"})
        got = wait_for(lambda m: m.get("method") == "session/cancel", 60)
        if got is None:
            return {"stopReason": "end_turn"}
        update(sid, sessionUpdate="tool_call_update", toolCallId="s1", status="failed")
        return {"stopReason": "cancelled"}
    if "crash" in text:
        chunk(sid, "Starting...")
        sys.stderr.write("fatal: something broke\n")
        sys.stderr.flush()
        os._exit(3)
    if "askme" in text:
        rid = next(ids)
        schema = {"type": "object", "required": ["source"], "properties": {
            "source": {"type": "string", "title": "Data source", "oneOf": [
                {"const": "usb", "title": "Direct USB read"}, {"const": "service", "title": "The vendor's local service"}]},
            "tests": {"type": "boolean", "title": "Add tests", "default": False},
            "retries": {"type": "integer", "title": "Retries", "minimum": 0, "maximum": 5}}}
        send({"jsonrpc": "2.0", "id": rid, "method": "elicitation/create",
              "params": {"sessionId": sid, "mode": "form", "message": "Which data source should I use?",
                         "requestedSchema": schema}})
        r = wait_for(lambda m: m.get("id") == rid and "method" not in m, 60)
        res = (r or {}).get("result") or {"action": "error", "error": (r or {}).get("error")}
        chunk(sid, f"Answer: {json.dumps(res, sort_keys=True)}.")
        return {"stopReason": "end_turn"}
    if "askurl" in text:
        rid = next(ids)
        send({"jsonrpc": "2.0", "id": rid, "method": "elicitation/create",
              "params": {"sessionId": sid, "mode": "url", "message": "Sign in", "url": "https://example.com/x"}})
        r = wait_for(lambda m: m.get("id") == rid and "method" not in m, 60)
        chunk(sid, f"URL reply: {json.dumps((r or {}).get('error') or (r or {}).get('result'))}.")
        return {"stopReason": "end_turn"}
    if "whoami" in text:
        chunk(sid, f"Model {config[sid]['model']}, effort {config[sid]['effort']}.")
        return {"stopReason": "end_turn"}
    if "refuse" in text:
        return {"stopReason": "refusal"}
    chunk(sid, f"You said: {text}.")
    return {"stopReason": "end_turn"}


def main() -> None:
    if "--crash-on-start" in ARGS:
        sys.stderr.write("cannot start: no configuration\n")
        sys.exit(2)
    threading.Thread(target=reader, daemon=True).start()
    while True:
        m = wait_for(lambda m: "method" in m, 3600)
        if m is None:
            continue
        mid, method, p = m.get("id"), m["method"], m.get("params") or {}
        if mid is None:
            continue                                          # notifications outside a turn
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": 1,
                "agentCapabilities": {"loadSession": "--no-load" not in ARGS,
                                      "sessionCapabilities": {} if "--no-delete" in ARGS else {"delete": {}},
                                      "promptCapabilities": {"image": True, "embeddedContext": True}},
                "agentInfo": {"name": "fake-agent", "title": "Fake Agent", "version": "0.3"},
                "authMethods": [{"id": "fake-login", "name": "Fake login", "description": "Sign in"}]}})
        elif method == "session/new":
            if "--auth-required" in ARGS:
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32000, "message": "Authentication required"}})
                continue
            sid = f"sess_{len(sessions) + 1}"
            sessions[sid] = p.get("cwd") or ""
            config[sid] = {"model": HM_DEFAULT if HM else "acme/small", "effort": "default"}
            result = {"sessionId": sid}
            if "--no-config" not in ARGS:
                result["configOptions"] = hm_options(sid) if HM else options(sid)
            send({"jsonrpc": "2.0", "id": mid, "result": result})
        elif method == "session/set_config_option" and HM:
            hm_set(mid, p)
        elif method == "session/set_config_option":
            sid, cid, val = p["sessionId"], p["configId"], p["value"]
            ok = (cid == "model" and val in EFFORTS) or (cid == "effort" and val in EFFORTS[config[sid]["model"]])
            if not ok:
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"invalid {cid}: {val}"}})
                continue
            config[sid][cid] = val
            if cid == "model" and config[sid]["effort"] not in EFFORTS[val]:
                config[sid]["effort"] = "default"
            send({"jsonrpc": "2.0", "id": mid, "result": {"configOptions": options(sid)}})
        elif method == "session/delete":
            deleted.append(p["sessionId"])
            send({"jsonrpc": "2.0", "id": mid, "result": {}})
        elif method == "session/load" and p["sessionId"] == "gone":
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": "Internal error"}})
        elif method == "session/load":
            sessions[p["sessionId"]] = p.get("cwd") or ""
            config.setdefault(p["sessionId"], {"model": HM_DEFAULT if HM else "acme/small", "effort": "default"})
            chunk(p["sessionId"], "(replayed history)", "old")
            send({"jsonrpc": "2.0", "id": mid, "result": {"configOptions": hm_options(p["sessionId"])} if HM else {}})
        elif method == "session/prompt":
            sid = p["sessionId"]
            text = " ".join(b.get("text", "") for b in p.get("prompt") or [] if b.get("type") == "text")
            try:
                result = prompt(sid, text)
            except Lost:
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": "Internal error", "data": {
                    "details": "unknown_execution: do not resend accepted input; a turn was lost when the gateway restarted"}}})
                continue
            if "--usage" in ARGS:
                n = turns[0]
                result["usage"] = {"inputTokens": 100 * n, "outputTokens": 10 * n, "cachedReadTokens": 1000 * n,
                                   "totalTokens": 1610 * n}
            send({"jsonrpc": "2.0", "id": mid, "result": result})
            if HM:
                hm_boundary(sid)
        else:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "Method not found"}})


if __name__ == "__main__":
    main()
