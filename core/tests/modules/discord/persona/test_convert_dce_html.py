"""scripts/convert_dce_html.py on a tiny synthetic DiscordChatExporter HTML export."""
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[5]
_spec = importlib.util.spec_from_file_location("convert_dce_html", ROOT / "scripts" / "convert_dce_html.py")
dce = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dce)

A = "<span class=chatlog__author title=alice01 data-user-id=111111111111111111>Alice</span>"
B = "<span class=chatlog__author title=bob02 data-user-id=222222222222222222>Bob</span>"
BOT = ("<span class=chatlog__author title=helper#0001 data-user-id=333333333333333333>Helper</span> "
       "<span class=chatlog__author-tag>APP</span>")


def _msg(mid, body, header="", reply=""):
    head = f"<div class=chatlog__header>{header} <span class=chatlog__timestamp title=x><a href=#>x</a></span></div>" \
        if header else ""
    aside = "<div class=\"chatlog__avatar a0\"></div>" if header else "<div class=chatlog__short-timestamp title=x>x</div>"
    return (f"<div id=chatlog__message-container-{mid} class=chatlog__message-container data-message-id={mid}>"
            f"<div class=chatlog__message><div class=chatlog__message-aside>{aside}</div>"
            f"<div class=chatlog__message-primary>{reply}{head}{body}</div></div></div>")


def _content(inner, edited=False):
    ed = " <span class=chatlog__edited-timestamp title=x>(edited)</span>" if edited else ""
    return f"<div class=\"chatlog__content chatlog__markdown\"><span class=chatlog__markdown-preserve>{inner}</span>{ed}</div>"


ID1 = 1000000000000000000   # snowflakes (any 64-bit ints work)
HTML = (
    "<!DOCTYPE html><html><head><style>.chatlog__message-group{}</style></head><body>"
    "<div class=preamble><div class=preamble__entries-container><div class=preamble__entry>Direct Messages</div>"
    "<div class=preamble__entry>Alice</div></div></div>\n<div class=\"chatlog\">\n"
    "<div class=chatlog__message-group>"
    + _msg(ID1, _content("hi &amp; hello\nline two <img loading=\"lazy\" class=\"chatlog__emoji \" alt=\"\U0001f600\" "
                          "title=\"grinning\" src=x>"), header=A)
    + _msg(ID1 + 1, _content("<span class=\"chatlog__markdown-mention\" title=\"bob02\">@Bob</span> see "
                              "<a href=\"https://example.com/a\">https://example.com/a</a> "
                              "<img class=\"chatlog__emoji \" alt=\"pepe\" src=x>", edited=True))
    + _msg(ID1 + 2, "<div class=chatlog__attachment><a href=\"https://cdn.discordapp.com/attachments/"
                    "999999999999999999/5/cat.png?ex=1\"><img class=chatlog__attachment-media src=x></a></div>")
    + "</div>\n<div class=chatlog__message-group>"
    + _msg(ID1 + 3, _content("<code class=\"chatlog__markdown-pre chatlog__markdown-pre--multiline\">a = 1\nb = 2</code>"),
           header=B, reply="<div class=chatlog__reply><div class=chatlog__reply-author title=alice01>Alice</div>"
                           "<div class=chatlog__reply-content><span class=chatlog__reply-link "
                           f"onclick=\"scrollToMessage(event,'{ID1}')\">hi</span></div></div>")
    + _msg(ID1 + 4, "<div class=chatlog__sticker title=\"wave hi\"><img class=chatlog__sticker--media src=x></div>")
    + "</div>\n<div class=chatlog__message-group>"
    + "<div id=chatlog__message-container-1000000000000000005 class=chatlog__message-container "
      "data-message-id=1000000000000000005><div class=chatlog__message><div class=chatlog__message-aside></div>"
      "<div class=chatlog__message-primary><span class=chatlog__system-notification-author title=alice01 "
      "data-user-id=111111111111111111>Alice</span> <span class=chatlog__system-notification-content> "
      "<span>started a call.</span> </span></div></div></div>"
    + "</div>\n<div class=chatlog__message-group>"
    + _msg(ID1 + 6, _content("beep"), header=BOT)
    + "</div>\n</div>\n<div class=postamble><div class=postamble__entry>Exported 7 message(s)</div></div></body></html>"
)


def _run(tmp_path, **kw):
    src = tmp_path / "export.html"
    src.write_text(HTML, encoding="utf-8")
    out = tmp_path / "out" / "export.jsonl"
    st = dce.convert(src, out, quiet=True, **kw)
    return st, out


def test_convert_fields(tmp_path):
    st, out = _run(tmp_path, max_mb=0)
    rows = [json.loads(x) for x in out.read_text(encoding="utf-8").splitlines()]
    assert st["messages"] == 7 and st["skipped_system"] == 1 and st["skipped_bots"] == 1
    assert st["channel"] == "999999999999999999" and st["preamble"] == ["Direct Messages", "Alice"]
    assert [r["author"] for r in rows] == ["Alice", "Alice", "Alice", "Bob", "Bob"]
    r0, r1, r2, r3, r4 = rows
    assert r0["text"] == "hi & hello\nline two \U0001f600"
    assert r0["username"] == "alice01" and r0["author_id"] == "111111111111111111"
    assert r0["ts"] == dce.snowflake_iso(str(ID1)) and r0["ts"].endswith("+00:00")
    assert r0["id"] == str(ID1) and r0["type"] == "default" and r0["reply_to"] is None
    assert r1["text"] == "@Bob see https://example.com/a :pepe:"          # no "(edited)" marker
    assert r2["attachments"] == ["cat.png"] and r2["text"] == "[attachment: cat.png]"
    assert r3["reply_to"] == str(ID1) and r3["text"] == "```\na = 1\nb = 2\n```"
    assert r4["text"] == "[sticker: wave hi]"
    assert all(r["channel"] == "999999999999999999" for r in rows)


def test_keep_flags_and_split(tmp_path):
    st, out = _run(tmp_path, keep_bots=True, keep_system=True, max_mb=0.0005)   # ~500 bytes per part
    assert st["written"] == 7 and len(st["files"]) > 1
    parts = sorted((tmp_path / "out" / "export").glob("part*.jsonl"))
    rows = [json.loads(x) for p in parts for x in p.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 7 and not out.exists()
    sysmsg = next(r for r in rows if r["type"] == "system")
    assert sysmsg["text"] == "started a call." and sysmsg["author_id"] == "111111111111111111"
    assert next(r for r in rows if r["author"] == "Helper")["bot"] is True


def test_nul_byte_does_not_swallow_following_messages():
    seg = ("<div class=chatlog__message-group>" + _msg(ID1, _content("a\x00b"), header=A)
           + _msg(ID1 + 1, _content("next")) + "</div>").encode()
    rows = dce.parse_group(seg)
    assert [r["text"] for r in rows] == ["a�b", "next"]


def test_unicode_line_separators_stay_on_one_jsonl_line(tmp_path):
    out = tmp_path / "x.jsonl"
    w = dce.Writer(out, 0)
    w.write({"text": "a b\u0085c d"})
    w.close()
    text = out.read_text(encoding="utf-8")
    assert len(text.splitlines()) == 1 and json.loads(text)["text"] == "a b\u0085c d"


def test_ingest_detects_jsonl(tmp_path):
    from connor.modules.discord.persona import ingest
    _, out = _run(tmp_path, max_mb=0)
    p = ingest.parse_json_text(out.read_text(encoding="utf-8"), name=out.name)
    assert p.format == "jsonl" and len(p.records) == 5
    f = p.mapping["json_fields"]
    assert (f["text"], f["author"], f["timestamp"], f["id"], f["channel"]) == \
        ("text", "author", "ts", "id", "channel")
    assert p.records[3].ts and p.records[0].channel == "999999999999999999"
