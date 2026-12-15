"""The style-drift ablation (variants/ablation.json) and its three prompt-text patches: rule1_plain, friend_marked,
owner_lines_near. Synthetic data only; every client is a stand-in."""
from __future__ import annotations

import asyncio
import copy
import json
import re

import pytest
from pb_helpers import DAY, NOW, build_source
from test_pb_run import argv, dry, held_tokens, plan

from persona_bench import cli
from persona_bench import configs as cfgs
from persona_bench import dataset as D
from persona_bench import fakes
from persona_bench import harness as H

ABLATION = [c for c in cfgs.load_file("ablation")]
NAMES = ["current_full", "rule1_plain", "friend_marked", "owner_lines_near", "combined_abc", "effort_medium"]
NOTE = "Only the ME lines above show how ME writes. The lines from Alex are Alex's own words and say nothing about ME's style."
HEAD = "How ME writes in this chat (real recent lines from ME, oldest first):"
ASK = "\n\nWrite ME's next reply as JSON."


def G():
    from connor.modules.discord.persona import generate
    return generate


def chat(n_me: int = 12) -> list[dict]:
    """Friend and owner lines alternating; owner line 10 is one the persona sent itself, owner line 5 is an attachment."""
    out, t = [], 1_000.0
    for i in range(n_me):
        out.append({"author": "them", "name": "Alex", "text": f"them line {i}", "ts": t, "id": f"t{i}", "local": True})
        t += 60
        text = "[attachment]" if i == 5 else f"me line {i}"
        out.append({"author": "me", "name": None, "text": text, "ts": t, "id": f"m{i}", "local": True, "by_connor": i == 10})
        t += 60
    out.append({"author": "them", "text": "newest friend words", "ts": t, "id": "t99", "local": True})      # no name key at all
    return out


def content(recent=None, **kw) -> str:
    recent = chat() if recent is None else recent
    return G().build_user_content("Alex", recent, {"text": "newest friend words", "ts": 9e3}, kw.pop("instruction", None), **kw)


# ---------------------------------------------------------------------------------------------- A: rule1_plain
def test_rule1_plain_replaces_only_the_list_of_style_words_in_rule_1():
    g = G()
    args = ("Dana", "alex", "profile", "", "", "stats", "examples")
    plain = g.build_system(*args)
    with cfgs.patched(("rule1_plain",)):
        got = g.build_system(*args)
        assert "OWN_LEAD" in dir(g) and g.OWN_LEAD != cfgs.RULE1_OLD
    assert g.build_system(*args) == plain and cfgs.RULE1_OLD in g.OWN_LEAD            # off again afterwards
    a, b = plain[0]["text"], got[0]["text"]
    assert "match the examples' length, casing, punctuation, slang, emoji and laughter style." in a
    assert "match the examples" not in b and "casing, punctuation, slang" not in b
    assert "1. Sound exactly like Dana: write it the way Dana would, matching their real lines below. Usually short." in b
    assert b == a.replace("match the examples' length, casing, punctuation, slang, emoji and laughter style.",
                          "write it the way Dana would, matching their real lines below.")      # nothing else moved
    assert "Use 2-3 separate messages only when Dana typically sends bursts" in b and "2. Never invent facts" in b
    assert got[1] == plain[1] and got[0].get("cache_control") == plain[0].get("cache_control")


def test_rule1_plain_fails_loudly_when_rule_1_was_reworded(monkeypatch):
    monkeypatch.setattr(G(), "OWN_LEAD", G().OWN_LEAD.replace("casing,", "capitals,"))
    with pytest.raises(RuntimeError, match="rule1_plain.*OWN_LEAD.*0 times"):
        with cfgs.patched(("rule1_plain",)):
            pass


# ---------------------------------------------------------------------------------------------- B: friend_marked
def test_friend_marked_tags_every_friend_line_and_adds_one_note_before_the_clock():
    base = content()
    with cfgs.patched(("friend_marked",)):
        out = content()
    assert "(friend)" not in base and "Only the ME lines" not in base
    assert len(re.findall(r"Alex \(friend\): them line \d+", out)) == 12 and not re.search(r"\] Alex: them", out)
    assert re.search(r"\] Alex \(friend\): newest friend words", out)                 # a line with no name key reads the friend's name
    assert len(re.findall(r"\] ME: me line \d+", out)) == 10 and "ME (sent by you): me line 10" in out      # the owner's lines are untouched
    assert "(friend)" not in "".join(re.findall(r"ME(?: \(sent by you\))?: [^\n]*", out))
    assert out.count(NOTE) == 1
    assert out.index("Newest message from Alex:") < out.index(NOTE) < out.index("Current time:")
    stripped = out.replace("\n\n" + NOTE, "").replace(" (friend)", "")
    assert stripped == base                                                           # nothing but the tags and the note changed


def test_friend_marked_tags_older_moments_too_uses_the_label_and_leaves_the_callers_messages_as_they_were():
    recent, older = chat(), [[{"author": "them", "name": None, "text": "old friend words", "ts": 5.0},
                              {"author": "me", "text": "old me words", "ts": 6.0}]]
    before = copy.deepcopy((recent, older))
    with cfgs.patched(("friend_marked",)):
        out = G().build_user_content("Alex", recent, {"text": "x", "ts": 1.0}, None, me_label="Dana", related=older)
    assert re.search(r"Alex \(friend\): old friend words", out) and re.search(r"Dana: old me words", out)
    assert out.count("Only the Dana lines above show how Dana writes.") == 1
    assert (recent, older) == before and "name" not in recent[-1]                    # the dicts went back, a missing name stays missing


def test_friend_marked_restores_the_messages_even_when_the_real_function_raises():
    recent = chat()
    before = copy.deepcopy(recent)

    def boom(*a, **k):
        raise ValueError("x")
    boom.__signature__ = __import__("inspect").signature(G().build_user_content)
    with pytest.raises(ValueError):
        cfgs._friend_marked(boom)("Alex", recent, None, None)
    assert recent == before


def test_friend_marked_fails_loudly_when_the_clock_line_is_gone():
    fake = lambda friend, recent, incoming, instruction, me_label="ME", related=None, notes="", targets=None, measured=True, hold=False: "no clock"   # noqa: E731
    with pytest.raises(RuntimeError, match="friend_marked.*Current time"):
        cfgs._friend_marked(fake)("Alex", chat(), None, None)


# ---------------------------------------------------------------------------------------------- C: owner_lines_near
def test_owner_lines_near_lists_the_newest_eight_real_owner_lines_right_before_the_reply_instruction():
    base = content()
    with cfgs.patched(("owner_lines_near",)):
        out = content()
    want = [f"me line {i}" for i in (2, 3, 4, 6, 7, 8, 9, 11)]               # 5 is an attachment and 10 was sent by the persona
    block = HEAD + "\n" + "\n".join(f"- {t}" for t in want)
    assert out.endswith(block + ASK) and out.count(HEAD) == 1
    assert out.replace("\n\n" + block, "") == base                             # nothing else changed
    assert "me line 10" not in block and "[attachment]" not in block and "me line 1\n" not in block
    assert HEAD not in base


def test_owner_lines_near_with_an_instruction_still_sits_last_and_few_or_no_lines_are_all_or_nothing():
    with cfgs.patched(("owner_lines_near",)):
        out = content(instruction="be brief")
        few = content(chat(3))
        none = content([m for m in chat() if m["author"] != "me"])
    assert out.index("Extra direction") < out.index(HEAD) < out.index("Write ME's next reply")
    assert few.count("\n- ") == 3 and none == content([m for m in chat() if m["author"] != "me"]) and HEAD not in none


def test_owner_lines_near_can_only_show_lines_it_was_given():
    """Pre-cut only: the block is made from `recent`, the lines before the incoming message, and from nothing else."""
    recent = chat()
    later = recent + [{"author": "me", "name": None, "text": "held out words", "ts": 99_999.0, "id": "x", "local": True}]
    with cfgs.patched(("owner_lines_near",)):
        given, extended = content(recent), content(later)
    assert "held out words" not in given and "held out words" in extended.split(HEAD)[1]      # it is there only when handed over
    assert all(t in given.split(HEAD)[0] for t in re.findall(r"^- (.*)$", given.split(HEAD)[1], re.M))   # each is also in the chat above
    long = chat(30)                                                          # 61 messages: the prompt shows the last 40, and so does the block
    with cfgs.patched(("owner_lines_near",)):
        out = content(long)
    shown = out.split(HEAD)[0]
    lines = re.findall(r"^- (.*)$", out.split(HEAD)[1], re.M)
    assert len(lines) == 8 and all(t in shown for t in lines) and "me line 0" not in shown and "me line 0" not in out.split(HEAD)[1]
    assert lines[-1] == "me line 29"
    quiet = chat(10) + [{"author": "them", "name": "Alex", "text": f"friend only {i}", "ts": 5e3 + i, "id": f"q{i}", "local": True} for i in range(40)]
    with cfgs.patched(("owner_lines_near",)):
        none_shown = content(quiet)
    assert HEAD not in none_shown and "me line" not in none_shown                # older owner lines are outside the prompt's window: not shown


def test_owner_lines_near_fails_loudly_when_the_reply_instruction_is_gone():
    fake = lambda friend, recent, incoming, instruction, me_label="ME", related=None, notes="", targets=None, measured=True, hold=False: "no ask"   # noqa: E731
    with pytest.raises(RuntimeError, match="owner_lines_near.*no longer in the user content"):
        cfgs._owner_lines_near(fake)("Alex", chat(), None, None)


# ---------------------------------------------------------------------------------------------- A + B + C
def test_the_three_patches_stack_and_all_come_off_again():
    g = G()
    keep = (g.build_user_content, g.OWN_LEAD, g.build_system)
    base = content()
    with cfgs.patched(("rule1_plain", "friend_marked", "owner_lines_near")):
        out = content()
        assert "write it the way" in g.OWN_LEAD
    assert (g.build_user_content, g.OWN_LEAD, g.build_system) == keep and content() == base
    assert "Alex (friend):" in out and out.count(NOTE) == 1 and out.endswith("\n- me line 11" + ASK) and HEAD in out
    assert out.index(NOTE) < out.index(HEAD)                                  # the note after the chat, the owner's lines last


# ---------------------------------------------------------------------------------------------- the file and the dry run
def test_the_ablation_file_has_the_six_variants_and_each_changes_one_thing():
    by = {c.name: c for c in ABLATION}
    assert list(by) == NAMES
    assert all(c.surface == {"profile": "me", "detail": "full"} for c in ABLATION) and not any(c.drop_friend_notes for c in ABLATION)
    assert [by[n].patches for n in NAMES[:5]] == [(), ("rule1_plain",), ("friend_marked",), ("owner_lines_near",),
                                                  ("rule1_plain", "friend_marked", "owner_lines_near")]
    e = by["effort_medium"]
    assert e.patches == () and e.effort == "medium" and e.thinking is None and e.model is None
    assert all(c.effort is None and c.model is None and c.thinking is None for c in ABLATION[:5])
    for c in ABLATION:
        assert set(c.settings_patch()["modules"]["discord"]) <= {"surface", "persona_effort"}
    assert cfgs.check_patch_targets() == []
    with pytest.raises(ValueError, match="built-in: ablation, basic, calibration, final, regression, vocab"):
        cfgs.load_file("no_such_variants")


def test_every_prompt_of_each_variant_has_what_it_should_and_no_held_out_line(tmp_path):
    src = build_source(tmp_path)
    records, data, rows, idx, leak = asyncio.run(plan(src, tmp_path / "w", ABLATION))
    assert len(records) == len(NAMES) * len(data.cases) and not any(r.error for r in rows)
    order = {c.id: n for n, c in enumerate(data.cases)}
    by = {n: [r for r in records if r["config"] == n] for n in NAMES}
    new_rule, old_rule = "write it the way dana would, matching their real lines below.", "match the examples' length, casing"
    note, head, tag = "only the me lines above show how me writes.", "how me writes in this chat (real recent lines from me", " (friend): "
    expect = {"current_full": (0, 0, 0), "rule1_plain": (1, 0, 0), "friend_marked": (0, 1, 0), "owner_lines_near": (0, 0, 1),
              "combined_abc": (1, 1, 1), "effort_medium": (0, 0, 0)}
    for name, (a, b, c) in expect.items():
        for r in by[name]:
            t = r["text"]
            assert (new_rule in t, old_rule not in t) == (bool(a), bool(a)), (name, "rule 1")
            assert (note in t and tag in t) == bool(b) and (note in t) == bool(b), (name, "friend lines")
            assert (head in t) == bool(c), (name, "owner lines")
            if c:
                tail = t.split(head)[1]
                assert tail.count(" - ") >= 1 and tail.rstrip().endswith("write me's next reply as json.")
    for r in records:                                                          # no held-out reply, this case's or a later case's
        for tok in held_tokens(data, order[r["case"]]):
            assert tok not in r["text"], (r["config"], tok)
    assert leak[1] == 0
    size = {n: sum(r["fresh"] for r in v) for n, v in by.items()}
    assert size["friend_marked"] > size["current_full"] and size["owner_lines_near"] > size["current_full"]
    assert size["combined_abc"] > size["current_full"] and size["effort_medium"] == size["current_full"] and size["rule1_plain"] == size["current_full"]
    cached = {n: sum(r["cached"] for r in v) for n, v in by.items()}                 # rule 1 is in the cached rules block, the rest is not
    assert cached["rule1_plain"] < cached["current_full"] == cached["friend_marked"] == cached["owner_lines_near"] == cached["effort_medium"]
    assert cached["combined_abc"] == cached["rule1_plain"]


def test_the_ablation_dry_run_prices_every_variant_and_writes_no_text(tmp_path):
    src = build_source(tmp_path)
    code, out, doc = dry(src, tmp_path / "a", "--variants-file", "ablation", "--repeat", "1")
    assert code == 0 and "DRY RUN" in out
    assert [c["name"] for c in doc["configs"]] == NAMES
    eff = {c["name"]: c for c in doc["configs"]}
    assert eff["effort_medium"]["effort"] == "medium" and eff["current_full"]["effort"] != "medium"
    assert all(eff[n]["patches"] == list(c.patches) for n, c in zip(NAMES, ABLATION))
    est = doc["estimate"]
    assert all(est[n]["calls"] == est["current_full"]["calls"] > 0 for n in NAMES)
    assert est["combined_abc"]["usd_upper"] > est["friend_marked"]["usd_upper"] > est["current_full"]["usd_upper"]
    assert est["owner_lines_near"]["usd_upper"] >= est["current_full"]["usd_upper"] >= est["rule1_plain"]["usd_upper"]      # 4 decimals: tiny prompts tie
    assert est["combined_abc"]["usd_upper"] > est["rule1_plain"]["usd_upper"]
    assert est["effort_medium"]["usd_upper"] == est["current_full"]["usd_upper"]
    assert "tk0" not in out and "Dana" not in out and "NO LIST PRICE" not in out


# ---------------------------------------------------------------------------------------------- the same cases in every run
def test_a_big_n_takes_every_case_there_is_and_dataset_reuses_exactly_those_cases_and_their_cutoff(tmp_path, monkeypatch):
    src = build_source(tmp_path)
    seen: list[dict] = []
    real = D.build_dataset

    def spy(conn, **kw):
        data = real(conn, **kw)
        seen.append({"ids": [c.id for c in data.cases], "cutoff": data.cutoff, "only_ids": kw.get("only_ids")})
        return data
    monkeypatch.setattr(cli.ds_mod, "build_dataset", spy)
    code, _, _ = dry(src, tmp_path / "a", "--n", "120", "--seed", "1", "--variants-file", "ablation")
    assert code == 0
    first = seen[-1]
    assert 20 < len(first["ids"]) < 120 and first["only_ids"] is None                  # fewer cases exist than were asked for: all taken
    files = sorted((tmp_path / "a" / "out").glob("dataset-*.jsonl"))
    assert len(files) == 1 and files[0].name.endswith(f"-seed1-n{len(first['ids'])}.jsonl")
    header, rows = D.read_dataset(files[0])
    assert [r["id"] for r in rows] == first["ids"] and header["cutoff"] == first["cutoff"]
    # reuse: another seed, another n and a later "now" still give those cases and that cutoff; no second dataset file is written
    lines: list[str] = []
    code = cli.main(argv(src, tmp_path / "b", "--dataset", str(files[0]), "--n", "5", "--seed", "77", "--now", str(NOW + 7 * DAY),
                         "--variants-file", "ablation"),
                    client_factory=lambda model: fakes.Forbidden(), say=lines.append)
    again = seen[-1]
    assert code == 0 and again["ids"] == first["ids"] and again["cutoff"] == first["cutoff"] and again["only_ids"] == set(first["ids"])
    assert not list((tmp_path / "b" / "out").glob("dataset-*.jsonl"))
    plan_doc = json.loads(sorted((tmp_path / "b" / "out").glob("dryrun-*.json"))[-1].read_text())
    assert plan_doc["cases"] == len(first["ids"]) and plan_doc["estimate"]["current_full"]["calls"] == len(first["ids"])
    assert plan_doc["dataset"] == files[0].name and f"reused {files[0].name}" in "\n".join(lines)      # it names the file it used, not one it never wrote


def test_the_hidden_now_flag_rebuilds_a_stored_cutoff_and_a_bigger_n_is_a_superset_of_a_smaller_one(tmp_path):
    """How the 120-case dataset is made: the old cutoff is rebuilt as `--now cutoff+30 days`, and with the same seed and
    cutoff the cases of a smaller n are a prefix of each friend's shuffled list, so they are all in the bigger one."""
    src = build_source(tmp_path)
    got = {}
    for sub, n, extra in (("a", "8", ()), ("b", "16", ()), ("c", "8", ())):
        if sub == "c":
            extra = ("--now", repr(got["a"][0]["cutoff"] + 30 * 86400))
        code, _, _ = dry(src, tmp_path / sub, "--n", n, "--seed", "3", *extra)
        assert code == 0
        got[sub] = D.read_dataset(next((tmp_path / sub / "out").glob("dataset-*.jsonl")))
    ids = {k: [r["id"] for r in v[1]] for k, v in got.items()}
    assert len(ids["a"]) == 8 and len(ids["b"]) == 16 and set(ids["a"]) < set(ids["b"])
    assert ids["c"] == ids["a"] and got["c"][0]["cutoff"] == pytest.approx(got["a"][0]["cutoff"], abs=1e-3)

def test_neutral_rules_takes_every_quoted_casual_phrase_out_of_the_rule_text():
    from connor.modules.discord.persona import generate as G
    texts = [G.OWN_LEAD, G.SHARED_RULES, G.SHARED_RULES_UNFILTERED, G.AUTO_RULES, G.AUTO_RULES_UNFILTERED]
    for old, _new in cfgs.NEUTRAL_EDITS:                       # each edit still has its anchor in the real rules
        assert any(old in t for t in texts), old
    after = [cfgs._neutral(t) for t in texts]
    for phrase in ("lemme", "gimme", '"ye"', "idk maybe", "texting style", "casually"):
        assert not any(phrase in t for t in after), phrase
    assert all("{me}" in t or "{friend}" in t for t in after)    # still templates; nothing else was dropped
