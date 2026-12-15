"""The feature gap (per-feature distance to the owner's held-out replies in units of the owner's own sampling noise), its
bootstrap noise, the run-to-run spread of --repeat, and the cost of --repeat. Synthetic text only."""
from __future__ import annotations

import json
import math
import random
import statistics

import pytest
from pb_helpers import build_source

from persona_bench import cli, fakes, gap, scoring
from persona_bench import harness as H
from persona_bench import stylometry as sty
from test_pb_run import argv, dry

FEATS = sty.SURFACE_FEATURES


def half_punct_pool(n: int = 40) -> list[list[str]]:
    """Half the replies end with a full stop, half don't: the end_punct share of a sample of m is Binomial(m, .5) / m."""
    return [["ok."] if i % 2 else ["ok"] for i in range(n)]


# ---------------------------------------------------------------------------------------------- the bootstrap noise
def test_bootstrap_sd_matches_the_binomial_sd_and_is_repeatable():
    pool, size = half_punct_pool(), 20
    nz = gap.noise(pool, size, reps=600, seed=3)
    assert nz.size == size and nz.reps == 600 and len(nz.rows) == 600
    assert nz.mean["end_punct"] == pytest.approx(0.5, abs=0.02)
    assert nz.sd["end_punct"] == pytest.approx(math.sqrt(0.25 / size), rel=0.1)           # 0.1118
    again = gap.noise(pool, size, reps=600, seed=3)
    assert again.sd == nz.sd                                                               # same seed, same resamples
    assert gap.noise(pool, size, reps=600, seed=4).sd["end_punct"] != nz.sd["end_punct"]
    assert gap.noise(pool, 80, reps=600, seed=3).sd["end_punct"] < nz.sd["end_punct"]      # a bigger sample is less noisy
    # resampling is of the pool as given: a feature the pool never has gets the floor, not zero
    assert nz.mean["link"] == 0 and nz.sd["link"] == pytest.approx(gap.SD_FLOOR * 0.1)


def test_noise_needs_real_replies_and_two_resamples():
    with pytest.raises(ValueError):
        gap.noise([["ok"]], 5)
    with pytest.raises(ValueError):
        gap.noise([[], [""]], 5)                                 # empty replies don't count
    with pytest.raises(ValueError):
        gap.noise(half_punct_pool(), 5, reps=1)


# ---------------------------------------------------------------------------------------------- the gap itself
def zero(**kw) -> dict:
    d = {k: 0.0 for k in FEATS}
    d.update(kw)
    return d


def test_gap_is_the_difference_over_the_noise_sd_and_the_score_is_the_mean_absolute_gap():
    sd = {k: 1.0 for k in FEATS} | {"end_punct": 0.1, "question": 0.05, "slang": 0.1}
    cfg = zero(end_punct=0.5, question=0.35, slang=0.1, laugh=0.04)          # 0.04 over a sd of 1 is a tiny gap
    truth = zero(end_punct=0.1, question=0.2, slang=0.2, laugh=0.0)
    g = gap.gaps(cfg, truth, sd)
    assert g["end_punct"] == pytest.approx(4.0) and g["question"] == pytest.approx(3.0)
    assert g["slang"] == pytest.approx(-1.0)                                  # signed: the configuration has less
    assert g["laugh"] == pytest.approx(0.04) and g["chars_mean"] == 0
    assert gap.score_of(g) == pytest.approx((4.0 + 3.0 + 1.0 + 0.04) / len(FEATS))
    assert gap.flagged(g) == ["end_punct", "question"]                        # over 2, furthest first; slang (1.0) is not
    assert gap.flagged(g, limit=0.5) == ["end_punct", "question", "slang"]


def test_one_feature_can_not_decide_the_score_and_a_gap_of_two_is_not_flagged():
    sd = {k: 1.0 for k in FEATS} | {"link": 0.005}
    g = gap.gaps(zero(link=0.5), zero(), sd)
    assert g["link"] == gap.GAP_CAP and gap.score_of(g) == pytest.approx(gap.GAP_CAP / len(FEATS))
    assert gap.gaps(zero(), zero(link=0.5), sd)["link"] == -gap.GAP_CAP
    assert gap.flagged(gap.gaps(zero(words_mean=2.0), zero(), {k: 1.0 for k in FEATS})) == []      # exactly 2.0 is not over 2


def test_a_reply_set_like_the_owner_scores_near_the_reference_and_a_stereotype_far_above_it():
    rng = random.Random(7)
    owner = [[rng.choice(["ok", "yeah sure", "what time?", "lol", "nah.", "see you at six"])] + ([rng.choice(["ok", "k"])] if rng.random() < .3 else [])
             for _ in range(300)]
    truth = rng.choices(owner, k=40)
    like = rng.choices(owner, k=40)
    stereotype = [["Sure! Happy to help :)", "lol that is so funny haha idk tbh"] for _ in range(40)]
    rep = gap.report(truth, {"like": [like], "stereotype": [stereotype]}, owner, seed=1, reps=200)
    like_s, ster_s = rep["configs"]["like"]["mean"], rep["configs"]["stereotype"]["mean"]
    assert rep["order"] == ["like", "stereotype"]
    assert like_s < 2 < ster_s and ster_s > 3 * like_s
    assert 0.2 < rep["reference"]["mean"] < 1.6 and like_s < 2 * rep["reference"]["mean"] + 0.5     # a fresh sample of the owner is near the reference
    assert {"end_punct", "slang", "laugh"} <= set(rep["configs"]["stereotype"]["flagged"])
    assert rep["configs"]["stereotype"]["per_feature"]["laugh"] > gap.GAP_FLAG   # too many laughs: positive


# ---------------------------------------------------------------------------------------------- --repeat
def test_repeat_spread_is_the_sd_of_the_per_run_scores_and_judges_differences():
    rng = random.Random(11)
    owner = [[rng.choice(["ok", "yeah sure", "what time?", "lol", "nah.", "see you at six"])] for _ in range(300)]
    truth = rng.choices(owner, k=40)
    runs = {"a": [rng.choices(owner, k=40) for _ in range(4)], "b": [rng.choices(owner, k=40) for _ in range(4)],
            "bland": [[["Sure, I would be happy to help with that."]] * 40 for _ in range(4)]}
    rep = gap.report(truth, runs, owner, seed=1, reps=200)
    nz = gap.noise(owner, 40, 200, 1)
    tf = sty.surface_features(truth)
    for name in ("a", "b"):
        per = [gap.score_of(gap.gaps(sty.surface_features(r), tf, nz.sd)) for r in runs[name]]
        c = rep["configs"][name]
        assert c["runs"] == pytest.approx(per) and c["n"] == 4
        assert c["sd"] == pytest.approx(statistics.stdev(per)) and c["mean"] == pytest.approx(statistics.fmean(per))
        assert c["min"] == min(per) and c["max"] == max(per)
    assert rep["configs"]["bland"]["sd"] == pytest.approx(0.0)                 # the same text every run: no spread
    assert rep["runs"] == 4
    # pooled over 3 configurations x (4 - 1) degrees of freedom; the constant one contributes a variance of 0
    expected_pooled = math.sqrt(3 * (rep["configs"]["a"]["sd"] ** 2 + rep["configs"]["b"]["sd"] ** 2) / 9)
    assert rep["pooled_sd"] == pytest.approx(expected_pooled)
    assert rep["configs"]["b"]["vs_first"]["verdict"] == "within noise"        # two samplers of the same writer
    assert rep["configs"]["bland"]["vs_first"]["verdict"] == "beyond noise"
    assert rep["configs"]["a"]["vs_first"] is None and "bland" not in rep["tied_with_best"]


def test_a_single_run_has_no_spread_and_says_the_noise_is_unknown():
    owner = half_punct_pool(60)
    rep = gap.report(owner[:20], {"a": [owner[20:40]], "b": [owner[40:]]}, owner, seed=1, reps=50)
    assert rep["configs"]["a"]["sd"] is None and rep["pooled_sd"] is None and rep["runs"] == 1
    assert rep["configs"]["b"]["vs_first"]["verdict"] == "unknown" and rep["tied_with_best"] == []
    md = scoring.markdown({"kind": "fake"}, scoring.score(owner[:20], {"a": owner[20:40], "b": owner[40:]}, owner, reps=20, elo_rounds=5), None)
    assert "NOT measured" in md and "--repeat" in md


# ---------------------------------------------------------------------------------------------- the report and the command line
def test_the_report_ranks_on_the_gap_and_puts_the_centroid_measures_under_a_not_used_heading(tmp_path):
    src = build_source(tmp_path)
    lines: list[str] = []
    assert cli.main(argv(src, tmp_path, "--fake", "--repeat", "2"), say=lines.append) == 0
    md = next((tmp_path / "out").glob("report-*-fake.md")).read_text(encoding="utf-8")
    i_gap, i_not = md.index("## Feature gap (the ranking)"), md.index("## Not used for ranking: Delta, distortion, Elo")
    assert i_gap < i_not and md.index("Chat features") < i_not
    assert md.index("### Distance to the owner's real held-out replies") > i_not and md.index("### Style Elo") > i_not
    assert "reward average-sounding text" in md[i_not:i_not + 700]
    assert "Run-to-run noise" in md and "runs per configuration: 2" in md
    assert "!" in md[md.index("### Chat features"):i_not]                      # something is flagged: the fakes are far from the owner
    doc = json.loads(next((tmp_path / "out").glob("results-*-fake.json")).read_text(encoding="utf-8"))
    g = doc["scores"]["gap"]
    assert g["runs"] == 2 and all(c["n"] == 2 and c["sd"] is not None for c in g["configs"].values())
    assert g["configs"]["a_full"]["sd"] > 0                                    # the owner-like stand-in is drawn from another seed in run 2
    assert len({H.run_seed(1, k) for k in range(5)}) == 5 and H.run_seed(1, 0) == 1          # run 1 keeps the run's own seed
    assert {r["run"] for r in doc["rows"]} == {0, 1} and len(doc["rows"]) == len(doc["cases"]) * 4 * 2
    out = "\n".join(lines)
    assert out.index("feature gap") < out.index("not used for ranking") and "run-to-run sd" in out
    assert "tk0" not in out and "tk0" not in md


def test_repeat_is_counted_in_the_dry_run_cost_and_the_cap_gate(tmp_path):
    src = build_source(tmp_path)
    _, out1, p1 = dry(src, tmp_path / "k1", "--configs", "a,d")
    _, out3, p3 = dry(src, tmp_path / "k3", "--configs", "a,d", "--repeat", "3")
    assert p1["repeat"] == 1 and p3["repeat"] == 3
    for name in ("a_full", "d_bare"):
        assert p3["estimate"][name]["calls"] == 3 * p1["estimate"][name]["calls"]
        assert 2.7 < p3["estimate"][name]["usd_upper"] / p1["estimate"][name]["usd_upper"] < 3.3     # other seeds pick other examples
    assert 2.7 < p3["total_usd_upper"] / p1["total_usd_upper"] < 3.3
    assert p3["total_usd_upper_per_run"] == pytest.approx(p3["total_usd_upper"] / 3, abs=1e-4)
    assert "--repeat 3" in out3 and "all 3 runs" in out3 and "(3 runs)" in out3 and "--repeat" not in out1
    # the cap gate sees all K runs: a cap that covers one run refuses three
    cap = p1["total_usd_upper"] * 1.5
    lines: list[str] = []
    made: list = []

    def factory(model):
        made.append(model)
        return fakes.FakeModel(lambda: ["yeah sure"])
    a = argv(src, tmp_path / "gate", "--configs", "a,d", "--run", "--max-usd", f"{cap:.4f}")
    assert cli.main(a + ["--repeat", "3"], client_factory=factory, say=lines.append) == 2
    assert made == [] and any("REFUSED" in x and "not under the cap" in x for x in lines)
    lines.clear()
    assert cli.main(argv(src, tmp_path / "ok", "--configs", "a,d", "--run", "--max-usd", f"{cap:.4f}"), client_factory=factory, say=lines.append) == 0


def test_a_real_run_with_repeat_runs_every_configuration_k_times_on_the_same_cases(tmp_path):
    src = build_source(tmp_path)
    counter = {"n": 0}

    def reply():
        counter["n"] += 1
        return ["ok." if counter["n"] % 3 else "ok"]
    lines: list[str] = []
    code = cli.main(argv(src, tmp_path, "--run", "--max-usd", "20", "--configs", "a,d", "--repeat", "3"),
                    client_factory=lambda m: fakes.FakeModel(reply), say=lines.append)
    assert code == 0
    doc = json.loads(next((tmp_path / "out").glob("results-*-live.json")).read_text(encoding="utf-8"))
    assert doc["meta"]["calls"] == 20 * 2 * 3 and doc["meta"]["repeat"] == 3 and doc["meta"]["runs_scored"] == 3
    for run in range(3):
        for name in ("a_full", "d_bare"):
            assert len([r for r in doc["rows"] if r["run"] == run and r["config"] == name]) == 20      # the same 20 cases each time
    g = doc["scores"]["gap"]
    assert g["configs"]["a_full"]["n"] == 3 and len(g["configs"]["a_full"]["runs"]) == 3 and g["pooled_sd"] is not None


def test_repeat_out_of_range_is_refused_before_anything_is_built(tmp_path):
    src = build_source(tmp_path)
    for bad in ("0", "-1", "51"):
        lines: list[str] = []
        assert cli.main(argv(src, tmp_path / f"r{bad}", "--repeat", bad), say=lines.append) == 2
        assert any("--repeat" in x for x in lines) and not (tmp_path / f"r{bad}" / "out").exists()
    assert cli.parse_args([]).repeat == 1
