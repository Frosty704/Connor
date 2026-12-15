"""The calibration block (the owner's own measured rates, in the system prompt), its 'calibration' patch, and the shipped
'calibration' variants file. Synthetic data only; every client is a stand-in."""
from __future__ import annotations

import asyncio
import json
import re
import sqlite3

import pytest
from pb_helpers import build_source
from test_pb_run import CUTOFF, argv, dry, plan

from persona_bench import calibration as cal
from persona_bench import configs as cfgs
from persona_bench import dataset as D
from persona_bench import harness as H
from persona_bench import stylometry as sty


@pytest.fixture(autouse=True)
def _no_block_left_behind():
    cfgs.set_calibration("")
    yield
    cfgs.set_calibration("")


def synthetic_pool() -> list[list[str]]:
    """100 replies, 120 messages; every number below was counted by hand."""
    pool = [["Sounds good."]] * 4                        # capital, ends with a full stop
    pool += [["what time are we meeting?"]] * 12        # a question, 5 words, 25 characters
    pool += [["lol nice!"]] * 4                          # laugh word, slang (lol), exclamation
    pool += [["yeah ok"]] * 60                           # slang (yeah, ok), 2 words, 7 characters
    pool += [["yeah ok", "yeah ok"]] * 20                # a burst of two
    return pool


# ---------------------------------------------------------------------------------------------- the numbers
def test_rates_match_the_hand_counted_synthetic_pool_and_the_benchmarks_own_feature_code():
    pool = synthetic_pool()
    r = cal.rates(pool)
    assert (r["messages"], r["replies"]) == (120, 100)
    assert r["end_punct"] == pytest.approx(20 / 120)               # 4 + 12 + 4 messages end in . ? !
    assert r["question"] == pytest.approx(12 / 120) and r["exclaim"] == pytest.approx(4 / 120)
    assert r["all_lower"] == pytest.approx(116 / 120)              # all but "Sounds good."
    assert r["laugh"] == pytest.approx(4 / 120)
    assert r["slang"] == pytest.approx(104 / 120)                  # "lol nice!" and every "yeah ok"
    assert r["msgs_per_reply"] == pytest.approx(1.2)
    assert r["top_opener_share"] == pytest.approx(0.8)             # "yeah" opens 80 of the 100 replies
    assert r["words_median"] == 2 and r["chars_median"] == 7       # 100 of 120 messages are "yeah ok" (7 characters); the mean is higher
    f = sty.surface_features(pool)                                 # the same code the gap is scored with
    for k in ("end_punct", "question", "exclaim", "all_lower", "laugh", "slang", "msgs_per_reply", "top_opener_share"):
        assert r[k] == f[k]


def test_the_block_says_those_numbers_in_plain_words():
    text = cal.render(cal.rates(synthetic_pool()))
    lines = text.splitlines()
    assert lines[0] == "## How {me} actually texts (measured on their own messages)"
    for needle in ("about 1 in 6 messages end with punctuation,",           # 16.7%
                   ", 1 in 10 have a question mark, 1 in 30 an exclamation mark",
                   "about 97 in 100 messages are all lowercase",                  # 96.7%
                   "about 1 in 30 messages have a laugh word (lol, haha), 9 in 10 a slang word",     # 86.7%
                   "typical message: 2 words, 7 chars; 1.2 messages per reply",
                   "the top first word starts about 8 in 10 replies"):
        assert needle in text, needle
    assert "only" not in lines[-1]                                    # an 80% opener is not "varied"
    assert sty.surface_features(synthetic_pool())["words_mean"] > 2.2 and sty.surface_features(synthetic_pool())["chars_mean"] > 8   # mean and median differ


def test_plain_rate_words_and_a_varied_opener_pool():
    cases = {0.0: "fewer than 1 in 100", 0.004: "fewer than 1 in 100", 0.01: "about 1 in 100", 0.125: "about 1 in 8",
             0.4: "about 1 in 2", 0.5: "about 5 in 10", 0.9: "about 9 in 10", 0.93: "about 93 in 100", 0.997: "nearly all"}
    for r, words in cases.items():
        assert cal.plain_rate(r) == words, r
    varied = [[f"{w} x"] for w in "alpha bravo charlie delta echo foxtrot golf hotel india juliet".split()] * 3
    text = cal.render(cal.rates(varied))
    assert "openers vary: the top first word starts only about 1 in 10 replies" in text


def test_the_block_is_short_plain_numbers_with_no_rules():
    worst = [[f"w{i} {i}"] for i in range(300)]                # every rate under 1 in 100: the longest wording ("fewer than 1 in 100")
    for pool in (synthetic_pool(), [[f"w{i} ok."] for i in range(50)], [["ok"]] * 30, worst):
        text = cal.template(pool).replace("{me}", "Dana")
        assert H.est_tokens(text) <= cal.MAX_TOKENS, H.est_tokens(text)
        assert not re.search(r"\b(never|always|must|don't|do not|avoid|should)\b", text, re.I)
        assert text.count("\n") == 5 and "{me}" not in text
    with pytest.raises(ValueError):
        cal.rates([[], [""]])                                         # nothing measured: no block


# ---------------------------------------------------------------------------------------------- the patch
def test_the_patch_appends_the_block_to_the_last_prompt_block_only_for_configurations_that_ask(tmp_path):
    src = build_source(tmp_path)
    block = cal.render(cal.rates(synthetic_pool()))
    cfgs.set_calibration(block)
    configs = [c for c in cfgs.load_file("calibration")][:2]
    assert [c.name for c in configs] == ["current_full", "current_full_calibrated"]
    records, data, rows, idx, leak = asyncio.run(plan(src, tmp_path / "w", configs))
    shown = D.norm_text(block.replace("{me}", "Dana"))                # the fixture's owner is called Dana
    by = {(r["case"], r["config"]): r for r in records}
    assert len(records) == 2 * len(data.cases)
    for c in data.cases:
        plain, calibrated = by[(c.id, "current_full")], by[(c.id, "current_full_calibrated")]
        assert shown not in plain["text"] and calibrated["text"].count(shown) == 1
        assert calibrated["cached"] == plain["cached"]                # the cached rules block is untouched: only the tail grew
        assert calibrated["fresh"] - plain["fresh"] == pytest.approx(H.est_tokens(block.replace("{me}", "Dana")), abs=3)
    assert "{me}" not in " ".join(r["text"] for r in records)
    assert leak[1] == 0                                               # the block holds no held-out line


def test_the_block_sits_at_the_end_of_the_system_text_not_in_the_rules():
    from connor.modules.discord.persona import generate as G
    block = "## How {me} actually texts (measured on their own messages)\n- x"
    cfgs.set_calibration(block)
    args = ("Dana", "alex", "profile", "", "", "stats", "examples")
    plain = G.build_system(*args)
    with cfgs.patched(("calibration",)):
        got = G.build_system(*args)
        kw = G.build_system(me="Dana", friend="alex", profile="p", friend_notes="", settings_notes="", stats="s", examples="e")
    assert G.build_system(*args) == plain                             # the patch is off again afterwards
    assert got[0] == plain[0] and got[0].get("cache_control")        # the cached block is the same object's content
    assert got[1]["text"] == plain[1]["text"].rstrip() + "\n\n## How Dana actually texts (measured on their own messages)\n- x"
    assert kw[1]["text"].endswith("## How Dana actually texts (measured on their own messages)\n- x")      # `me` as a keyword too


def test_a_calibration_patch_without_a_block_fails_loudly_instead_of_changing_nothing():
    from connor.modules.discord.persona import generate as G
    with cfgs.patched(("calibration",)):
        with pytest.raises(RuntimeError, match="no block to append"):
            G.build_system("Dana", "alex", "p", "", "", "s", "e")
    assert cfgs.check_patch_targets() == [] and "calibration" in cfgs.PATCHES


# ---------------------------------------------------------------------------------------------- pre-cut numbers only
def held_out_looks_different(src) -> None:
    """Every owner line from the held-out period gets capitals and exclamation marks: rates that leak show it."""
    con = sqlite3.connect(src / "connor.sqlite3")
    con.execute("UPDATE persona_messages SET text = 'WOW ' || text || '!!!' WHERE author = 'me' AND ts >= ?", (CUTOFF,))
    con.commit()
    con.close()


def test_the_block_is_computed_from_replies_before_the_cut_only(tmp_path):
    src = build_source(tmp_path)
    held_out_looks_different(src)
    code, out, doc = dry(src, tmp_path / "a", "--variants-file", "calibration", "--n", "30")
    assert code == 0
    rt = doc["calibration"]["rates"]
    assert rt["exclaim"] == 0 and rt["end_punct"] == 0 and rt["all_lower"] == 1.0          # none of the "WOW ...!!!" is in them
    assert "fewer than 1 in 100 messages end with punctuation," in doc["calibration"]["block"]
    assert "fewer than 1 in 100 an exclamation mark" in doc["calibration"]["block"] and "nearly all messages are all lowercase" in doc["calibration"]["block"]
    con = sqlite3.connect(src / "connor.sqlite3")
    try:
        before = con.execute("SELECT COUNT(*) FROM persona_messages WHERE author = 'me' AND ts < ?", (CUTOFF,)).fetchone()[0]
    finally:
        con.close()
    assert 0 < doc["calibration"]["from_messages"] <= before        # a subset of what the owner wrote before the cut (Connor's lines are out)
    # the same dataset the run built: the rates are exactly those of its pre-cut pool
    _, cases = D.read_dataset(next((tmp_path / "a" / "out").glob("dataset-*.jsonl")))
    assert all(c["reference"][0].startswith("WOW ") for c in cases)                         # the held-out lines really are the changed ones


def test_leaking_the_truth_into_the_rates_would_be_seen_by_the_test_above(tmp_path, monkeypatch):
    """Break it on purpose: hand the held-out replies to the calibration code and the leak check above must fire."""
    src = build_source(tmp_path)
    held_out_looks_different(src)
    real = cal.rates
    monkeypatch.setattr(cli_module(), "calibration", type("C", (), {"rates": staticmethod(lambda pool: real(pool + _truth_of(src))),
                                                                  "render": staticmethod(cal.render)}))
    code, out, doc = dry(src, tmp_path / "a", "--variants-file", "calibration", "--n", "30")
    assert code == 0 and doc["calibration"]["rates"]["exclaim"] > 0


def cli_module():
    from persona_bench import cli
    return cli


def _truth_of(src) -> list[list[str]]:
    con = sqlite3.connect(src / "connor.sqlite3")
    try:
        return [[t] for (t,) in con.execute("SELECT text FROM persona_messages WHERE author = 'me' AND ts >= ?", (CUTOFF,))]
    finally:
        con.close()


# ---------------------------------------------------------------------------------------------- the dry run and the variants file
def test_the_dry_run_prints_the_block_with_a_placeholder_for_the_name_and_costs_each_variant(tmp_path):
    src = build_source(tmp_path)
    code, out, doc = dry(src, tmp_path / "a", "--variants-file", "calibration", "--repeat", "2")
    assert code == 0 and doc["repeat"] == 2
    assert "## How {me} actually texts (measured on their own messages)" in out and "calibration block" in out
    assert "Dana" not in out and "tk0" not in out                      # the owner's name is a placeholder in the console
    assert "current_full_calibrated" in doc["calibration"]["for"] and "current_full" not in doc["calibration"]["for"]
    assert doc["calibration"]["tokens_est"] <= cal.MAX_TOKENS
    names = [c["name"] for c in doc["configs"]]
    assert names == ["current_full", "current_full_calibrated", "examples_only_calibrated", "current_full_calibrated_sonnet"]
    est = doc["estimate"]
    assert all(est[n]["calls"] == 2 * 20 for n in names) and all(est[n]["usd_upper"] > 0 for n in names)
    assert est["current_full_calibrated"]["usd_upper"] > est["current_full"]["usd_upper"]               # the block costs tokens
    assert est["examples_only_calibrated"]["usd_upper"] < est["current_full_calibrated"]["usd_upper"]
    assert est["current_full_calibrated_sonnet"]["usd_upper"] > 5 * est["current_full_calibrated"]["usd_upper"]   # sonnet vs haiku list prices
    assert "NO LIST PRICE" not in out
    assert not any(c["model"] != "claude-haiku-5-5" for c in doc["configs"][:3]) and doc["configs"][3]["model"] == "claude-sonnet-5-5"
    cfgs.set_calibration("")


def test_the_calibration_variants_file_loads_with_the_owners_settings_otherwise(tmp_path):
    full = cfgs.load_file("calibration")
    by = {c.name: c for c in full}
    assert list(by) == ["current_full", "current_full_calibrated", "examples_only_calibrated", "current_full_calibrated_sonnet"]
    assert by["current_full"].patches == () and by["current_full"].model is None and by["current_full"].surface == {"profile": "me", "detail": "full"}
    assert by["current_full_calibrated"].patches == ("calibration",) and by["current_full_calibrated"].model is None
    assert by["examples_only_calibrated"].patches == cfgs._no_profile() + ("calibration",) and by["examples_only_calibrated"].drop_friend_notes
    s = by["current_full_calibrated_sonnet"]
    assert s.patches == ("calibration",) and s.model == "claude-sonnet-5-5" and s.provider is None and not s.drop_friend_notes
    assert s.surface == by["current_full_calibrated"].surface and (s.effort, s.thinking, s.safety, s.mode) == (None,) * 4   # owner's, otherwise
    for c in full:                                                    # nothing but patches and the model differs from the owner's settings
        assert set(c.settings_patch()["modules"]["discord"]) <= {"surface", "persona_model"}
    src = build_source(tmp_path)
    sb = H.Sandbox(src, tmp_path / "w").build()

    async def go():
        with sb.use():
            svc, _ = await H.make_service(sb.data / "settings.json")
            base = H.baseline_patch(svc)
            out = []
            for c in full:
                H.apply_config(svc, base, c)
                out.append(H.effective(svc, c, "auto"))
            return out
    try:
        eff = asyncio.run(go())
    finally:
        sb.close()
    keep = ("profile", "detail", "examples", "anchors", "strength", "note", "effort", "thinking", "safety", "mode")
    assert all({k: e[k] for k in keep} == {k: eff[0][k] for k in keep} for e in eff)          # the owner's settings, all four
    assert [e["model"] for e in eff] == ["claude-haiku-5-5"] * 3 + ["claude-sonnet-5-5"]


def test_the_price_table_knows_the_sonnet_the_calibration_variant_uses():
    from connor import llm
    one, unpriced = H.Pricing().cost(llm.ref("anthropic", "claude-sonnet-5-5"), 1000, 500, 100)
    assert not unpriced and one == pytest.approx((1000 * 2.50 + 500 * 2.00 + 100 * 10.00) / 1e6)
    assert H.estimate([{"kind": "reply", "model": llm.ref("anthropic", "claude-sonnet-5-5"), "cached": 1, "fresh": 1, "out": 1, "cache_key": 1}],
                      H.Pricing()).unpriced == set()
