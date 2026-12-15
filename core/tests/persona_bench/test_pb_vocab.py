"""The owner-vocabulary guard (variants/vocab.json): the avoid list computed from the owner's own pre-cut replies, variant G's
prompt line, variant H's one regeneration, and the dry run's cost. Synthetic data only; every client is a stand-in."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from types import SimpleNamespace as NS

import pytest
from pb_helpers import build_source
from test_pb_run import CUTOFF, argv, dry

from persona_bench import cli
from persona_bench import configs as cfgs
from persona_bench import dataset as D
from persona_bench import fakes
from persona_bench import harness as H
from persona_bench import vocab as V

NAMES = ["current_full", "combined_abc", "avoid_words", "avoid_words_check"]
ABC = ("rule1_plain", "friend_marked", "owner_lines_near")


@pytest.fixture(autouse=True)
def _clean_state():
    cfgs.set_avoid_words(())
    cfgs.set_calibration("")
    yield
    cfgs.set_avoid_words(())
    cfgs.set_calibration("")


def G():
    from connor.modules.discord.persona import generate
    return generate


def pool_of(rates: dict[str, int], n: int = 1000) -> list[list[str]]:
    """n one-message replies; `rates` = how many of them contain each word (inside a plain sentence)."""
    out = [["see you at noon then"]] * n
    i = 0
    for word, count in rates.items():
        for _ in range(count):
            out[i] = [f"so {word} that works"]
            i += 1
    assert i <= n
    return out


# ---------------------------------------------------------------------------------------------- the avoid list
def test_rarely_used_words_are_listed_and_words_the_owner_does_use_never_are():
    pool = pool_of({"u": 20, "ok": 17, "yeah": 100, "lol": 30, "nah": 5, "kinda": 3, "tho": 2, "bro": 1})     # per 1000 messages
    got = V.owner_avoid_words(pool, k=50)
    assert "u" not in got and "ok" not in got and "yeah" not in got and "lol" not in got       # 2%, 1.7%, 10%, 3%
    assert "nah" not in got and "kinda" not in got                                              # 0.5% and exactly 0.3%: not under the threshold
    assert "tho" in got and "bro" in got                                                        # 0.2% and 0.1%
    assert {"lmao", "haha", "lowkey", "tbh", "fr", "bet", "ur", "yea"} <= set(got)               # never used: listed
    assert len(got) == len(set(got)) and set(got) <= set(V.CANDIDATES)


def test_the_list_is_most_generic_first_capped_at_k_and_a_fixed_order_():
    pool = pool_of({"ok": 17})
    full = V.owner_avoid_words(pool, k=100)
    assert full[:6] == ["lol", "yeah", "bro", "yea", "lmao", "kinda"]                           # V.GENERIC_FIRST, "ok" being the owner's own
    assert V.owner_avoid_words(pool, k=12) == full[:12] and len(V.owner_avoid_words(pool)) == 12
    assert V.owner_avoid_words(pool, k=3) == ["lol", "yeah", "bro"] and V.owner_avoid_words(pool, k=0) == []
    assert V.owner_avoid_words(pool) == V.owner_avoid_words(list(pool))                         # same answer for the same replies


def test_stretched_forms_count_as_the_word_for_the_owner_and_for_the_check():
    assert [V.normalize(t) for t in ("lmaooo", "LOOOL", "lolol", "lmfaooo", "hahahaha", "hahah", "yeaaa", "broooo", "okkk", "ok")] == \
           ["lmao", "lol", "lol", "lmfao", "haha", "haha", "yea", "bro", "ok", "ok"]
    assert V.normalize("bromance") == "bromance" and V.normalize("lollipop") == "lollipop" and V.normalize("ha") == "ha"
    stretched = pool_of({"lmaooooo": 6, "loooool": 6, "broooo": 4})                             # each 0.4% to 0.6%: the owner does say them
    got = V.owner_avoid_words(stretched, k=100)
    assert "lmao" not in got and "lol" not in got and "bro" not in got and "haha" in got


def test_the_threshold_can_be_moved_and_the_order_is_the_fixed_generic_one():
    owner = pool_of({"tho": 2, "bro": 8, "nah": 5, "u": 20})                                    # 0.2%, 0.8%, 0.5%, 2%
    wide = V.owner_avoid_words(owner, k=50, max_rate=0.01)                                      # under 1%: bro and nah join, u still never
    narrow = V.owner_avoid_words(owner, k=50)
    assert {"bro", "nah", "tho"} <= set(wide) and "u" not in wide and "bro" not in narrow and "nah" not in narrow and "tho" in narrow
    assert wide == [w for w in V.CANDIDATES if w in set(wide)]                                  # in the fixed most-generic-first order


def test_too_few_owner_messages_give_no_list():
    assert V.owner_avoid_words(pool_of({}, n=V.MIN_MESSAGES - 1)) == []
    assert V.owner_avoid_words(pool_of({}, n=V.MIN_MESSAGES))
    assert V.owner_avoid_words([[], [""]]) == []


def test_only_the_replies_it_is_handed_count():
    """The pre-cut guarantee at its root: the function reads nothing but its argument. A held-out reply that would change the
    answer changes it only when it is handed over."""
    precut = pool_of({"ok": 17})
    held_out = [["bro bro lmao tho bet ur"]] * 100
    assert V.owner_avoid_words(precut, k=50) == V.owner_avoid_words(list(precut), k=50)
    assert "bro" in V.owner_avoid_words(precut, k=50) and "bro" not in V.owner_avoid_words(precut + held_out, k=50)


def test_found_matches_whole_words_only_in_list_order():
    words = ("bro", "ok", "lol", "bet")
    assert V.found(["that is wild bro", "Ok."], words) == ["bro", "ok"]
    assert V.found(["lmaooo no way"], ("lmao",)) == ["lmao"] and V.found(["LOOOL"], words) == ["lol"]
    assert V.found(["bromance is okay", "a lollipop", "better", "broken", "ok-ish"], ("bro", "ok", "lol", "bet")) == ["ok"]    # only "ok-ish" has a whole ok
    assert V.found([], words) == [] and V.found(["fine"], ()) == []


# ---------------------------------------------------------------------------------------------- G: the prompt line
ARGS = ("Dana", "alex", "profile", "", "", "stats", "examples")


def test_g_appends_one_line_to_the_end_of_the_uncached_block_and_nothing_else():
    g = G()
    cfgs.set_avoid_words(["bro", "lmao", "tho"])
    plain = g.build_system(*ARGS)
    with cfgs.patched(("avoid_words",)):
        got = g.build_system(*ARGS)
        kw = g.build_system(me="Dana", friend="alex", profile="p", friend_notes="", settings_notes="", stats="s", examples="e")
    assert g.build_system(*ARGS) == plain                                                       # off again afterwards
    assert got[:-1] == plain[:-1] and got[0].get("cache_control")                               # the cached rules block is untouched
    assert "cache_control" not in got[-1] and got[-1]["text"] == plain[-1]["text"].rstrip() + \
        "\n\nDana almost never uses these words, so don't: bro, lmao, tho"
    assert kw[-1]["text"].endswith("Dana almost never uses these words, so don't: bro, lmao, tho")      # `me` as a keyword too
    assert got[-1]["text"].count("almost never uses these words") == 1 and "{me}" not in got[-1]["text"]


def test_g_without_a_list_fails_loudly_instead_of_changing_nothing():
    with cfgs.patched(("avoid_words",)):
        with pytest.raises(RuntimeError, match="no words to list"):
            G().build_system(*ARGS)
    assert cfgs.check_patch_targets() == [] and {"avoid_words", "avoid_words_check"} <= set(cfgs.PATCHES)


def test_g_stacks_with_the_calibration_block_and_the_three_edits():
    g = G()
    cfgs.set_avoid_words(["bro"])
    cfgs.set_calibration("## How {me} actually texts (measured on their own messages)\n- x")
    with cfgs.patched(ABC + ("calibration", "avoid_words")):
        text = g.build_system(*ARGS)[-1]["text"]
    assert text.index("actually texts") < text.index("almost never uses these words") and text.endswith("don't: bro")


# ---------------------------------------------------------------------------------------------- the files
def test_the_vocab_file_has_the_two_baselines_and_g_and_h():
    by = {c.name: c for c in cfgs.load_file("vocab")}
    assert list(by) == NAMES
    assert [by[n].patches for n in NAMES] == [(), ABC, ABC + ("avoid_words",), ABC + ("avoid_words", "avoid_words_check")]
    assert by["combined_abc"].patches == {c.name: c for c in cfgs.load_file("ablation")}["combined_abc"].patches
    assert all(c.surface == {"profile": "me", "detail": "full"} and not c.drop_friend_notes for c in by.values())
    assert all(c.effort is None and c.model is None and c.thinking is None for c in by.values())


# ---------------------------------------------------------------------------------------------- H: one regeneration
class Scripted:
    """A client that answers request after request from a list (a string is the model's text, an Exception is raised)."""

    def __init__(self, answers):
        self.answers, self.messages, self.requests = list(answers), self, []

    async def create(self, **kw):
        self.requests.append(kw)
        a = self.answers.pop(0) if self.answers else self.answers_last
        if isinstance(a, Exception):
            raise a
        return NS(content=[NS(type="text", text=a)], usage=None, stop_reason="end_turn")

    answers_last = fakes.reply_json(["fine by me"])


async def run_h(src, work, answers, words=("bro", "bet"), patches=ABC + ("avoid_words", "avoid_words_check"), cases=4):
    """Every one of the first `cases` cases through one configuration, each with its own Scripted(answers) client."""
    from persona_bench.harness import Sandbox
    sb = Sandbox(src, work).build()
    conn = sb.conn()
    prefixes = H.friend_prefixes(sb.data / "settings.json")
    D.mark_connor(conn, prefixes)
    data = D.build_dataset(conn, cutoff=CUTOFF, n=60, seed=1, prefixes=prefixes, topic_check=lambda t: "hospital" in t)
    conn.close()
    data.cases = data.cases[:cases]
    sb.cut(CUTOFF)
    clients: list[Scripted] = []
    cfgs.set_avoid_words(words)
    with sb.use():
        from connor.modules.discord.persona import search, store
        store.ensure_schema()
        search.ensure_index(False)
        svc, core = await H.make_service(sb.data / "settings.json")
        base = H.baseline_patch(svc)
        c = cfgs.from_dict({"name": "h", "profile": "me", "detail": "full", "patches": list(patches)})

        def client_for(cfg, case):
            clients.append(Scripted(answers))
            return clients[-1]
        with H.no_network():
            rows = await H.replay(svc, data, [c], client_for, base=base, seed=1)
    sb.close()
    return rows, clients


def reply(*msgs):
    return fakes.reply_json(list(msgs))


def test_h_regenerates_once_with_a_note_naming_the_word_and_keeps_the_new_reply(tmp_path):
    src = build_source(tmp_path)
    rows, clients = asyncio.run(run_h(src, tmp_path / "w", [reply("bro that is wild"), reply("that is wild")]))
    assert len(rows) == 4 and all(r.messages == ["that is wild"] and r.guards == [V.G_REGEN] for r in rows)
    for c in clients:
        assert len(c.requests) == 2
        first, second = (json.dumps(r["messages"]) for r in c.requests)
        note = "Don't use this word: bro. Dana almost never writes it. Write the reply the way Dana otherwise does."
        assert note not in first and second.count(note) == 1 and second.startswith(first[:-3])     # the same request plus the note
        assert c.requests[0]["system"] == c.requests[1]["system"]                                  # and G's line is in both
        assert "almost never uses these words, so don't: bro, bet" in json.dumps(c.requests[1]["system"])


def test_h_names_every_word_found_and_a_stretched_form_counts(tmp_path):
    src = build_source(tmp_path)
    rows, clients = asyncio.run(run_h(src, tmp_path / "w", [reply("broooo", "bet it is"), reply("sounds good")], cases=1))
    assert rows[0].messages == ["sounds good"] and len(clients[0].requests) == 2
    assert "Don't use these words: bro, bet. Dana almost never writes them." in json.dumps(clients[0].requests[1]["messages"])


def test_h_never_asks_twice_and_keeps_the_second_reply_when_it_still_has_the_word(tmp_path):
    src = build_source(tmp_path)
    rows, clients = asyncio.run(run_h(src, tmp_path / "w", [reply("bro what"), reply("bro again"), reply("clean third")]))
    assert all(r.messages == ["bro again"] and r.guards == [V.G_REGEN, V.G_STILL] for r in rows)
    assert all(len(c.requests) == 2 and len(c.answers) == 1 for c in clients)                  # the third answer was never asked for


def test_h_does_not_regenerate_a_clean_reply_and_costs_one_call(tmp_path):
    src = build_source(tmp_path)
    rows, clients = asyncio.run(run_h(src, tmp_path / "w", [reply("that is wild brother, bromance and all")]))
    assert all(r.messages and r.guards == [] for r in rows) and all(len(c.requests) == 1 for c in clients)    # "brother" is not "bro"


def test_h_never_empties_a_reply(tmp_path):
    src = build_source(tmp_path)
    empty = json.dumps({"messages": [], "confidence": 0.9, "escalate": False, "safety": False, "reason": "x"})
    rows, clients = asyncio.run(run_h(src, tmp_path / "w", [reply("bro what"), empty]))
    assert all(r.messages == ["bro what"] and r.guards == [V.G_EMPTY] and not r.empty for r in rows)
    rows, clients = asyncio.run(run_h(src, tmp_path / "w2", [reply("bro what"), RuntimeError("provider down")]))
    assert all(r.messages == ["bro what"] and r.guards == [V.G_FAILED] and not r.empty for r in rows)
    assert all(len(c.requests) == 2 for c in clients)


def test_g_alone_makes_one_call_and_leaves_the_reply_as_it_is(tmp_path):
    src = build_source(tmp_path)
    rows, clients = asyncio.run(run_h(src, tmp_path / "w", [reply("bro that is wild")], patches=ABC + ("avoid_words",)))
    assert all(r.messages == ["bro that is wild"] and r.guards == [] for r in rows) and all(len(c.requests) == 1 for c in clients)


def test_regen_counts_from_the_guards():
    rows = [NS(config="h", ran=True, guards=g) for g in ([], [V.G_REGEN], [V.G_REGEN, V.G_STILL], [V.G_EMPTY], [V.G_FAILED], [], ["laughter trimmed"])]
    rows += [NS(config="g", ran=True, guards=[]), NS(config="h", ran=False, guards=[])]
    assert V.regen_counts(rows, ["h"]) == {"h": {"replies": 7, "regenerations": 4, "still_has_word": 1, "kept_first": 2}}


# ---------------------------------------------------------------------------------------------- the dry run and the report
def held_out_owner_says(src, text: str) -> None:
    """Every owner line from the held-out period gets `text` added: a list that leaks it shows."""
    con = sqlite3.connect(src / "connor.sqlite3")
    con.execute("UPDATE persona_messages SET text = text || ? WHERE author = 'me' AND ts >= ?", (text, CUTOFF))
    con.commit()
    con.close()


@pytest.fixture
def small_floor(monkeypatch):
    monkeypatch.setattr(V, "MIN_MESSAGES", 20)           # the synthetic owner has about 80 messages before the cut, not 300


def test_the_dry_run_prints_the_avoid_list_and_prices_the_regeneration(tmp_path, small_floor):
    src = build_source(tmp_path)
    code, out, doc = dry(src, tmp_path, "--variants-file", "vocab")
    assert code == 0 and "DRY RUN" in out
    assert [c["name"] for c in doc["configs"]] == NAMES
    words = doc["avoid_words"]["words"]
    assert doc["avoid_words"]["for"] == ["avoid_words", "avoid_words_check"] and words
    assert words == ["bro", "yea", "lmao", "kinda", "nah", "ur", "tho", "haha", "bet", "lowkey", "fr", "tbh"]     # the first 12 the owner never says
    assert "lol" not in words and "ok" not in words and "yeah" not in words                  # the synthetic owner does say these
    assert "avoid list (12 casual words" in out and "  " + ", ".join(words) in out and doc["avoid_words"]["max_owner_rate"] == 0.003
    assert "Dana" not in out and "tk0" not in out and "NO LIST PRICE" not in out
    est = doc["estimate"]
    n = est["current_full"]["calls"]
    assert n > 0 and all(est[x]["calls"] == n for x in ("combined_abc", "avoid_words")) and est["avoid_words_check"]["calls"] == round(1.3 * n)
    assert est["avoid_words_check"]["assumed_regen_rate"] == 0.3 and "assumed_regen_rate" not in est["avoid_words"]
    assert est["avoid_words"]["usd_upper"] >= est["combined_abc"]["usd_upper"] > est["current_full"]["usd_upper"] - 1e-4
    h, g = est["avoid_words_check"], est["avoid_words"]                                      # same prompts, 30% more calls
    for k in ("usd_upper", "usd_if_cache_hits", "usd_chars_over_3"):
        assert h[k] == pytest.approx(1.3 * g[k], rel=1e-3, abs=2e-4), k
    assert "ASSUMED 30%" in out and "avoid_words_check: calls and $ include" in out
    assert doc["total_usd_upper"] == pytest.approx(sum(e["usd_upper"] for e in est.values()), abs=5e-4)     # the total counts the regenerations too
    assert doc["total_usd_upper"] > sum(est[n_]["usd_upper"] for n_ in NAMES if n_ != "avoid_words_check") + g["usd_upper"] - 1e-3


def test_the_list_is_computed_from_replies_before_the_cut_only(tmp_path, small_floor):
    clean, dirty = tmp_path / "clean", tmp_path / "dirty"
    clean.mkdir()
    dirty.mkdir()
    a, b = build_source(clean), build_source(dirty)
    held_out_owner_says(b, " bro lowkey lmao kinda dude bro bro")      # every held-out owner line is full of the listed words
    _, _, d1 = dry(a, clean, "--variants-file", "vocab")
    _, _, d2 = dry(b, dirty, "--variants-file", "vocab")
    assert d1["avoid_words"]["words"] == d2["avoid_words"]["words"] and "bro" in d2["avoid_words"]["words"]
    _, cases = D.read_dataset(next((dirty / "out").glob("dataset-*.jsonl")))
    assert all("bro lowkey" in c["reference"][0] for c in cases)           # the held-out lines really are the changed ones
    assert d1["avoid_words"]["from_messages"] == d2["avoid_words"]["from_messages"] > 0


def test_leaking_the_truth_into_the_list_would_be_seen_by_the_test_above(tmp_path, small_floor, monkeypatch):
    """Break it on purpose: hand the held-out owner replies to the list code and the pre-cut check must fire."""
    clean, dirty = tmp_path / "clean", tmp_path / "dirty"
    clean.mkdir()
    dirty.mkdir()
    a, b = build_source(clean), build_source(dirty)
    held_out_owner_says(b, " bro")
    con = sqlite3.connect(b / "connor.sqlite3")
    held = [[t] for (t,) in con.execute("SELECT text FROM persona_messages WHERE author = 'me' AND ts >= ?", (CUTOFF,))]
    con.close()
    _, _, d1 = dry(a, clean, "--variants-file", "vocab")
    real = V.owner_avoid_words
    monkeypatch.setattr(cli.vocab, "owner_avoid_words", lambda pool, **kw: real(list(pool) + held, **kw))      # the break
    _, _, d2 = dry(b, dirty, "--variants-file", "vocab")
    assert "bro" in d1["avoid_words"]["words"] and "bro" not in d2["avoid_words"]["words"]       # the leak would show


def test_avoid_max_pct_moves_the_threshold(tmp_path, small_floor):
    src = build_source(tmp_path)
    con = sqlite3.connect(src / "connor.sqlite3")                                            # the owner says "bro" in 2 of their pre-cut lines
    con.execute("UPDATE persona_messages SET text = text || ' bro' WHERE id IN (SELECT id FROM persona_messages WHERE author = 'me' AND ts < ? LIMIT 2)", (CUTOFF,))
    con.commit()
    con.close()
    _, _, narrow = dry(src, tmp_path / "n", "--variants-file", "vocab", "--avoid-max-pct", "0.5")
    _, out, wide = dry(src, tmp_path / "w", "--variants-file", "vocab", "--avoid-max-pct", "10")
    assert "bro" not in narrow["avoid_words"]["words"] and "bro" in wide["avoid_words"]["words"] and "lol" not in wide["avoid_words"]["words"]
    assert narrow["avoid_words"]["max_owner_rate"] == 0.005 and wide["avoid_words"]["max_owner_rate"] == 0.1 and "under 10.0% of their" in out


def test_the_dry_run_makes_no_regeneration_of_its_own_even_when_its_stand_in_word_is_on_the_list(tmp_path, small_floor):
    """The stand-in's reply must hold no listed word: otherwise the dry run itself regenerates every reply (and the assumed share
    is added on top). Here the threshold is so high that "ok" (the plain stand-in's reply) is listed."""
    assert "mm" not in V.CANDIDATES and json.loads(H.CANNED_REPLY_CLEAN)["messages"] == ["mm"]
    src = build_source(tmp_path)
    _, _, doc = dry(src, tmp_path, "--variants-file", "vocab", "--avoid-max-pct", "90")
    assert "ok" in doc["avoid_words"]["words"]
    est = doc["estimate"]
    assert est["avoid_words"]["calls"] == est["current_full"]["calls"] and est["avoid_words_check"]["calls"] == round(1.3 * est["current_full"]["calls"])


def test_an_empty_list_stops_the_run_instead_of_running_a_copy_of_the_baseline(tmp_path):
    src = build_source(tmp_path)                                             # about 80 owner messages: under the 300 floor
    code, out, doc = dry(src, tmp_path, "--variants-file", "vocab")
    assert code == 2 and doc is None and "avoid list is empty" in out and "avoid_words, avoid_words_check" in out
    code, out, doc = dry(src, tmp_path / "x", "--variants-file", "ablation")           # configurations without the patches don't need a list
    assert code == 0 and doc["avoid_words"] is None and "avoid list" not in out


def test_a_fake_run_counts_the_regenerations_in_the_report(tmp_path, small_floor, monkeypatch):
    monkeypatch.setitem(fakes.FAKE_STYLES, "repeating", lambda case, pool, rng: ["bro that is wild"])      # the 4th stand-in
    src = build_source(tmp_path)
    lines: list[str] = []
    assert cli.main(argv(src, tmp_path, "--fake", "--variants-file", "vocab"), say=lines.append) == 0
    out = "\n".join(lines)
    md = next((tmp_path / "out").glob("report-*-fake.md")).read_text(encoding="utf-8")
    assert "## Owner-vocabulary guard" in md and "| avoid_words_check |" in md and "bro, " in md
    res = json.loads(next((tmp_path / "out").glob("results-*-fake.json")).read_text(encoding="utf-8"))
    d = res["meta"]["regenerations"]["avoid_words_check"]
    # the fourth stand-in (the H configuration) always says "bro", which is on the list: every reply is regenerated once, and still has it
    assert d["replies"] > 10 and d["regenerations"] == d["replies"] == d["still_has_word"] and d["kept_first"] == 0
    assert f"avoid_words_check: {d['regenerations']} of {d['replies']} replies regenerated" in out
    assert "Dana" not in md and "tk0" not in md


def test_estimate_arithmetic():
    e = H.Estimate(calls=10, cached=100, fresh=50, out=20, usd=1.0, usd_cached=0.5, usd_high=1.5, unpriced={"m"})
    s = H.scaled(e, 1.3)
    assert (s.calls, s.cached, s.fresh, s.out) == (13, 130, 65, 26) and (s.usd, s.usd_cached, s.usd_high) == pytest.approx((1.3, 0.65, 1.95))
    x = H.minus(s, e)
    assert x.calls == 3 and x.usd == pytest.approx(0.3)
    p = H.plus(e, x)
    assert p.calls == 13 and p.usd == pytest.approx(1.3) and p.unpriced == {"m"}
