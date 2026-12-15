"""coding_agent: the agent's questions (ACP elicitation, form mode) - shown, answered from the card,
by tool or by reply text, declined, cancelled; URL mode refused; the capability is advertised."""
from __future__ import annotations

import json

import pytest

from connor.modules.coding_agent import elicit
from connor.modules.coding_agent import speech
from connor.tools import registry

from test_coding_agent import env, wait_for  # noqa: F401  (fixture + helper)


END = ("done", "failed", "cancelled")


def answer_of(t) -> dict:
    msg = t.message
    return json.loads(msg[msg.index("Answer: ") + 8:].rstrip("."))


async def test_capability_is_advertised(env):
    e = await env()
    await registry.call(e.core, "coding_task_start", {"task": "simple: hi"})
    await e.done()
    init = next(m for m in e.received() if m.get("method") == "initialize")["params"]
    assert init["clientCapabilities"]["elicitation"] == {"form": {}}


async def test_question_answered_by_tool(env):
    e = await env()
    await registry.call(e.core, "coding_task_start", {"task": "askme: which source"})
    assert await wait_for(lambda: e.svc.task is not None and e.svc.task.ask is not None)
    t = e.svc.task
    assert t.status == "needs_input" and t.running
    d = t.card_data()
    assert d["ask"]["message"] == "Which data source should I use?" and [f["key"] for f in d["ask"]["fields"]] == \
        ["source", "tests", "retries"]
    st = await registry.call(e.core, "coding_task_status", {})
    assert "Which data source" in st.blocks[0]["text"] and "Direct USB read" in st.blocks[0]["text"]
    assert any("has a question" in s for s in e.voice.said)
    bad = await registry.call(e.core, "coding_task_answer", {"answers": {"Data source": "usb", "retries": 9}})
    assert bad.is_error and "at most 5" in bad.blocks[0]["text"] and t.ask is not None
    ok = await registry.call(e.core, "coding_task_answer", {"answers": {"Data source": "the vendor service", "Add tests": "yes"}})
    assert not ok.is_error, ok.blocks[0]["text"]
    t = await e.done(statuses=END)
    assert answer_of(t) == {"action": "accept", "content": {"source": "service", "tests": True}}
    assert t.status == "done" and t.ask is None


async def test_question_answered_by_reply_text_in_order(env):
    e = await env()
    await registry.call(e.core, "coding_task_start", {"task": "askme"})
    assert await wait_for(lambda: e.svc.task is not None and e.svc.task.ask is not None)
    r = await registry.call(e.core, "coding_task_reply", {"text": "1A, no, 2"})
    assert not r.is_error, r.blocks[0]["text"]
    t = await e.done(statuses=END)
    assert answer_of(t)["content"] == {"source": "usb", "tests": False, "retries": 2}


async def test_question_from_the_card_and_decline(env):
    e = await env()
    await registry.call(e.core, "coding_task_start", {"task": "askme"})
    assert await wait_for(lambda: e.svc.task is not None and e.svc.task.ask is not None)
    r = await e.core.hub.handlers["coding_agent.answer"]({"action": "decline"}, None)
    assert r["ok"]
    t = await e.done(statuses=END)
    assert answer_of(t) == {"action": "decline"}


async def test_cancel_while_asking(env):
    e = await env()
    await registry.call(e.core, "coding_task_start", {"task": "askme"})
    assert await wait_for(lambda: e.svc.task is not None and e.svc.task.ask is not None)
    r = await registry.call(e.core, "coding_task_cancel", {})
    assert not r.is_error and "Cancelling" in r.blocks[0]["text"]
    t = await e.done(statuses=("cancelled", "done"))
    assert t.ask is None


async def test_url_mode_is_refused(env):
    e = await env()
    await registry.call(e.core, "coding_task_start", {"task": "askurl"})
    t = await e.done()
    assert "-32602" in t.message and t.ask is None


def test_fields_and_matching():
    fs = elicit.fields({"type": "object", "required": ["pick"], "properties": {
        "pick": {"type": "string", "enum": ["alpha", "beta"], "enumNames": ["Alpha route", "Beta route"]},
        "tags": {"type": "array", "items": {"type": "string", "enum": ["x", "y", "z"]}, "maxItems": 2},
        "name": {"type": "string", "maxLength": 5}}})
    assert [f["type"] for f in fs] == ["choice", "multi", "string"]
    assert elicit.validate(fs, {"pick": "the second one", "tags": "x and z"}) == {"pick": "beta", "tags": ["x", "z"]}
    assert elicit.validate(fs, {"pick": "alfa route"})["pick"] == "alpha"
    with pytest.raises(elicit.AnswerError):
        elicit.validate(fs, {"tags": ["x", "y", "z"]})            # required pick missing + too many tags
    with pytest.raises(elicit.AnswerError):
        elicit.validate(fs, {"pick": "alpha", "name": "toolong"})


def test_plain_text_questions_count_as_questions():
    assert speech.looks_like_question("Two options:\n- A\n- B\n\nReply with something like 1A, 2A and I'll build it.\n"
                                      "The final summary will list the sensors found.")
    assert speech.looks_like_question("Should I also add tests?")
    assert not speech.looks_like_question("Done. I updated the greeting and ran the tests.")
