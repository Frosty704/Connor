"""persona_bench stylometry and scoring on synthetic text: features, distortion, Delta, background, style Elo."""
from __future__ import annotations

import random

import pytest

from persona_bench import scoring
from persona_bench import stylometry as sty


def test_surface_features_on_known_text():
    sample = [["hey what's up", "lol not much."], ["Sounds good!"], ["why?"], ["ok :wave: <:cat:123456789012345678>"]]
    f = sty.surface_features(sample)
    msgs = 5
    assert f["msgs_per_reply"] == pytest.approx(5 / 4)
    assert f["single_message_reply"] == pytest.approx(3 / 4)
    assert f["question"] == pytest.approx(1 / msgs)                      # "why?"
    assert f["exclaim"] == pytest.approx(1 / msgs)
    assert f["end_punct"] == pytest.approx(3 / msgs)                    # "lol not much." "Sounds good!" "why?"
    assert f["end_period"] == pytest.approx(1 / msgs)
    assert f["laugh"] == pytest.approx(1 / msgs)
    assert f["custom_emoji"] == pytest.approx(1 / msgs)
    assert f["lower_start"] == pytest.approx(4 / 5)                     # only "Sounds good!" starts upper
    assert f["all_lower"] == pytest.approx(4 / 5)
    assert f["chars_mean"] == pytest.approx(sum(len(m) for r in sample for m in r) / msgs)
    assert set(f) == set(sty.SURFACE_FEATURES)


def test_emoji_and_slang_and_apostrophes():
    f = sty.surface_features([["idk tbh \U0001F602"], ["dont know"], ["I don't know"]])
    assert f["emoji"] == pytest.approx(1 / 3)
    assert f["slang"] == pytest.approx(1 / 3)
    assert f["dropped_apostrophe"] == pytest.approx(1 / 3)
    assert f["slang"] > 0 and f["emoji"] > 0


def test_empty_sample_is_all_zeros_not_an_error():
    f = sty.surface_features([[], []])
    assert all(v == 0.0 for v in f.values())
    assert sty.distortion_distance([[]], [["hello there"]]) == pytest.approx(1.0)


def test_distortion_masks_content_words_and_keeps_style():
    d = sty.distort("Hello there, you! 42 times :) <:cat:123456789012345678>")
    assert d.startswith("***** there, you! ## *****")
    assert ":)" in d and sty.CUSTOM_EMOJI_MARK in d
    assert "Hello" not in d and "times" not in d
    # what is said doesn't matter, how it is typed does: same function words and punctuation, different content
    assert sty.distort("Cats like mice, you!") == sty.distort("Dogs like bone, you!")
    assert sty.distort("sure, whatever") != sty.distort("Sure. Whatever!")


def test_distortion_distance_separates_typing_habits():
    lowerish = [["yeah i think so lol", "idk"], ["nah not really", "lol"], ["ok sounds good"]] * 6
    lowerish2 = [["yeah i guess so lol", "dunno"], ["nah not much", "lol"], ["ok that works"]] * 6
    formal = [["Certainly, I would be delighted to assist you with that request."], ["Thank you for your message."]] * 9
    assert sty.distortion_distance(lowerish, lowerish2) < sty.distortion_distance(lowerish, formal)
    assert sty.distortion_distance(lowerish, lowerish) == pytest.approx(0.0, abs=1e-9)


def _author(kind: str, rng: random.Random, n: int):
    """Two invented writers with different function-word habits."""
    if kind == "terse":
        pool = ["yeah i think so", "nah i dont know", "ok sure", "idk it is fine", "lol yeah", "i guess so tho", "nope", "that is fine ya"]
    else:
        pool = ["Well, it was the best of the options that we had.", "There is nothing more to say about it at all.",
                "They were all of them there by the time we arrived.", "Which of the two would you rather have?"]
    return [[rng.choice(pool)] for _ in range(n)]


def test_burrows_delta_is_closer_for_the_same_writer():
    rng = random.Random(3)
    pool = _author("terse", rng, 400) + _author("formal", rng, 400)
    bg = sty.Background.fit(pool, 40, chunks=60, seed=1)
    a1, a2 = _author("terse", rng, 40), _author("terse", rng, 40)
    b1 = _author("formal", rng, 40)
    assert bg.delta(a1, a2) < bg.delta(a1, b1)
    assert bg.delta(a1, a1) == pytest.approx(0.0, abs=1e-9)
    assert 0.0 <= bg.delta(a1, b1) <= 2.0


def test_delta_needs_other_writers_and_ignores_rare_words():
    rng = random.Random(8)
    owner = _author("terse", rng, 300)
    others = _author("formal", rng, 300) + _author("terse", rng, 100)           # the people around the owner
    bg = sty.Background.fit(owner, 40, chunks=60, seed=1, population=others)
    assert bg.population_based and len(bg.fw_idx) == sty.DELTA_WORDS
    a1, a2, f1 = _author("terse", rng, 40), _author("terse", rng, 40), _author("formal", rng, 40)
    assert bg.delta(a1, a2) < bg.delta(a1, f1)
    rare = [["they're coming"]] + a1[1:]                                        # one rare contraction can't swing the distance
    assert abs(bg.delta(rare, a2) - bg.delta(a1, a2)) < 0.15
    assert all(abs(z) <= sty.DELTA_CLIP for z in bg.z_fw(f1))
    assert not sty.Background.fit(owner, 40, chunks=20, seed=1).population_based


def test_surface_distance_is_in_noise_units():
    rng = random.Random(4)
    pool = _author("terse", rng, 400)
    bg = sty.Background.fit(pool, 40, chunks=80, seed=1)
    s1, s2 = _author("terse", rng, 40), _author("terse", rng, 40)
    formal = _author("formal", rng, 40)
    same, far = bg.surface(s1, s2), bg.surface(s1, formal)
    assert same < 1.5                                   # two samples of one writer differ by about the noise
    assert far > 2 * same
    assert max(bg.surface_diffs(s1, formal).values()) <= sty.SURFACE_CAP


def test_repeated_opener_and_closer_show_up():
    varied = [[w + " it is fine"] for w in ("yeah", "ok", "sure", "no", "hm", "well", "nice", "cool")]
    echo = [["Sam. it is fine \U0001F602"] for _ in range(8)]
    fv, fe = sty.surface_features(varied), sty.surface_features(echo)
    assert fe["top_opener_share"] == 1.0 and fv["top_opener_share"] == pytest.approx(1 / 8)
    assert fe["top_closer_share"] == 1.0
    assert fe["distinct_opener_ratio"] < fv["distinct_opener_ratio"]
    assert sty.opener(["Sam. you in?"]) == "sam" and sty.closer(["you in? \U0001F602"]) == "\U0001F602"


def test_mattr_does_not_fall_just_because_text_is_longer():
    words = [f"w{i % 40}" for i in range(400)]
    assert sty.mattr(words[:60]) == pytest.approx(sty.mattr(words, 50), abs=0.12)
    assert sty.mattr([]) == 0.0


# ---------------------------------------------------------------------------------------------- scoring and Elo
def _scenario(seed: int = 5, n: int = 36):
    rng = random.Random(seed)
    truth = _author("terse", rng, n)
    pool = _author("terse", rng, 300)
    return truth, pool, rng


def test_elo_orders_a_good_imitation_above_a_bad_one():
    truth, pool, rng = _scenario()
    outputs = {"formal": _author("formal", rng, len(truth)),         # the wrong writer
               "terse": _author("terse", rng, len(truth)),           # the right one, as well as a model could
               "empty": [[] for _ in truth]}
    res = scoring.score(truth, outputs, pool, seed=2, reps=40, chunks=60, elo_rounds=120)
    order = [p for p in res["elo"]["order"] if p != scoring.OWNER2]
    assert order[0] == "terse" and order[-1] in ("formal", "empty")
    assert res["elo"]["ratings"]["terse"] > res["elo"]["ratings"]["formal"] + 50
    by = {s["name"]: s for s in res["configs"]}
    assert by["terse"]["mean"] < by["formal"]["mean"]
    assert by["empty"]["empty"] == len(truth)
    assert by["formal"]["vs_first"] is None and by["terse"]["vs_first"]["baseline"] == "formal"
    assert by["terse"]["vs_first"]["mean"] < 0 and by["terse"]["vs_first"]["closer_share"] > 0.9


def test_the_ceiling_is_the_owner_against_the_owner():
    truth, pool, rng = _scenario(seed=7)
    outputs = {"terse": _author("terse", rng, len(truth)), "formal": _author("formal", rng, len(truth))}
    res = scoring.score(truth, outputs, pool, seed=3, reps=40, chunks=60, elo_rounds=60)
    by = {s["name"]: s for s in res["configs"]}
    assert res["ceiling"]["mean"] < by["formal"]["mean"]
    assert abs(res["ceiling"]["mean"] - by["terse"]["mean"]) < 0.5 * by["formal"]["mean"]
    assert scoring.OWNER2 in res["elo"]["ratings"]


def test_score_is_deterministic_for_a_seed_and_checks_its_input():
    truth, pool, rng = _scenario(seed=9, n=20)
    outputs = {"x": _author("terse", rng, 20)}
    a = scoring.score(truth, outputs, pool, seed=4, reps=20, chunks=30, elo_rounds=20)
    b = scoring.score(truth, outputs, pool, seed=4, reps=20, chunks=30, elo_rounds=20)
    assert a == b
    with pytest.raises(ValueError):
        scoring.score(truth, {"x": outputs["x"][:5]}, pool)
    with pytest.raises(ValueError):
        scoring.score(truth[:2], {"x": outputs["x"][:2]}, pool)


def test_wilson_and_judge_summary():
    lo, hi = scoring.wilson(50, 100)
    assert lo < 0.5 < hi
    j = scoring.judge_summary([{"valid": True, "correct": True}, {"valid": True, "correct": False}, {"valid": False, "correct": None}])
    assert j == {"judged": 3, "valid": 2, "accuracy": 0.5, "ci95": j["ci95"], "fooled": 1}


def test_markdown_has_numbers_and_no_message_text():
    truth = [[f"sentinel{i}word is here"] for i in range(12)]
    rng = random.Random(1)
    pool = _author("terse", rng, 60)
    res = scoring.score(truth, {"a": truth, "b": [["Certainly, thank you."]] * 12}, pool, seed=1, reps=10, chunks=20, elo_rounds=10)
    md = scoring.markdown({"created": "x", "kind": "fake", "seed": 1, "fake": True, "friends": 2, "holdout": "from today"}, res)
    assert "FAKE MODEL OUTPUT" in md and "Style Elo" in md and "ceiling" in md
    assert "sentinel" not in md
