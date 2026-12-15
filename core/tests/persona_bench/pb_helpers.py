"""A synthetic data folder shaped like Connor's: connor.sqlite3 (persona tables), persona\\profile.md and card.md,
settings.json. Every message carries a token of its own (tk0000x...), so a prompt can be searched for anything that
should not be in it."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

NOW = 1_790_000_000.0            # a fixed "today": the tests pass it as --now
DAY = 86400
N_EX = 90                        # one exchange a day, the last one yesterday
ALEX, SAM = "alex", "sam"
THEM = ["did you see the game last night", "want to grab lunch tomorrow", "that movie was longer than i thought",
        "can you send me the notes from class", "the new cafe downtown is pretty good", "how was your weekend",
        "i finally finished that book", "what time are you free later"]
ME = ["yeah it was a good one", "sure around noon works", "ha right felt like three hours", "ok sending them tonight",
      "oh nice we should go", "pretty chill mostly napped", "no way how was the ending", "after six probably"]
CONNOR_AUTO = 80                 # exchange whose owner line Connor really sent (a persona_log auto_sent row)
CONNOR_GROUP = 75                # its owner line is the same words as a line Connor sent to a group
CONNOR_OLD = 10                  # one before the cut: must stay out of the pool
SAME_WORDS_OTHER_FRIEND = 70     # the log says Connor sent these words to the OTHER friend: this one is the owner's own
SENSITIVE = 66                   # the friend writes about a hospital: skipped as a private topic
PROFILE_MARK, CARD_MARK = "profilemarkxq", "cardmarkxq"


def tk(i: int) -> str:
    return f"tk{i:04d}x"


def friend_of(i: int) -> str:
    return ALEX if i % 2 == 0 else SAM


def ts_of(i: int) -> float:
    return NOW - (N_EX - i) * DAY + 40_000 + (i % 5) * 600


def them_text(i: int) -> str:
    return tk(2 * i) + " " + (THEM[i % len(THEM)] if i != SENSITIVE else "my mom is in the hospital tonight")


def me_text(i: int) -> str:
    return tk(2 * i + 1) + " " + ME[i % len(ME)]


def build_source(tmp: Path) -> Path:
    src = tmp / "src"
    (src / "persona").mkdir(parents=True)
    (src / "persona" / "profile.md").write_text(f"Dana texts short and lowercase. {PROFILE_MARK}", encoding="utf-8")
    (src / "persona" / "card.md").write_text(f"WHO: Dana. {CARD_MARK}", encoding="utf-8")
    from connor.modules.discord.persona import store
    con = sqlite3.connect(src / "connor.sqlite3")
    con.executescript(store.SCHEMA)
    con.execute("CREATE TABLE IF NOT EXISTS persona_group_messages(id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id TEXT, msg_id TEXT, "
                "author TEXT, name TEXT, text TEXT, ts REAL, via TEXT, reply_to TEXT, attachments TEXT)")
    for i in range(N_EX):
        f, ts = friend_of(i), ts_of(i)
        ch = f"ch_{f}"
        con.execute("INSERT INTO persona_messages(channel_id, friend, author, text, ts, msg_id, source) VALUES(?,?,?,?,?,?,?)",
                    (ch, f, "them", them_text(i), ts, f"m{2 * i}", "jsonl"))
        me = me_text(i)
        if i == CONNOR_GROUP:
            me = "ha that is hilarious honestly"
        con.execute("INSERT INTO persona_messages(channel_id, friend, author, text, ts, msg_id, source) VALUES(?,?,?,?,?,?,?)",
                    (ch, f, "me", me, ts + 60, f"m{2 * i + 1}", "jsonl"))
        if i % 3 == 0:                                   # a second line of the same reply (a burst of two)
            con.execute("INSERT INTO persona_messages(channel_id, friend, author, text, ts, msg_id, source) VALUES(?,?,?,?,?,?,?)",
                        (ch, f, "me", tk(1000 + i) + " lol ok", ts + 80, f"b{i}", "jsonl"))
        if i in (CONNOR_AUTO, CONNOR_OLD):
            con.execute("INSERT INTO persona_log(ts, friend, action, incoming, messages) VALUES(?,?,?,?,?)",
                        (ts + 65, f, "auto_sent", them_text(i), json.dumps([me])))
        if i == SAME_WORDS_OTHER_FRIEND:                 # sent to the other friend, five days later: not this line
            con.execute("INSERT INTO persona_log(ts, friend, action, incoming, messages) VALUES(?,?,?,?,?)",
                        (ts + 5 * DAY, ALEX if f == SAM else SAM, "auto_sent", "x", json.dumps([me])))
    con.execute("INSERT INTO persona_log(ts, friend, action, incoming, messages) VALUES(?,?,?,?,?)",
                (ts_of(CONNOR_GROUP) + 70, "grp1", "group_sent", "x", json.dumps(["Ha that is hilarious   honestly"])))
    con.execute("INSERT INTO persona_group_messages(channel_id, msg_id, author, name, text, ts, via) VALUES(?,?,?,?,?,?,?)",
                ("g1", "gm1", "me", "Dana", "ha that is hilarious honestly", ts_of(CONNOR_GROUP) + 70, "auto"))
    con.commit()
    con.close()
    from connor.config import SettingsStore
    SettingsStore(src / "settings.json").update({
        "general": {"user_name": "Dana"},
        "modules": {"discord": {"persona_enabled": True, "persona_provider": "anthropic", "persona_model": "claude-haiku-5-5",
                                "friends": [{"name": ALEX, "auto_reply": True, "notes": "likes games"},
                                            {"name": SAM, "auto_reply": False}]}}})
    return src
