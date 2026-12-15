"""The recent window (--calib-days): the owner's real replies from the N days just before the cut set the calibration block's
rates and the feature gap's bootstrap noise, instead of the all-time pool. The window filter, its fallback, that no held-out
reply gets in, the numbers, and the drift table. Synthetic data only; every client is a stand-in."""
from __future__ import annotations

import json
import re
import sqlite3

import pytest
from pb_helpers import DAY, build_source
from test_pb_run import CUTOFF, argv, dry

from persona_bench import calibration as cal
from persona_bench import cli, fakes, gap, scoring
from persona_bench import dataset as D
from persona_bench import stylometry as sty

C = 1_000_000_000.0                     # a cut, for the unit tests


def reply(tag: str) -> list[str]:
    return [tag]


# ---------------------------------------------------------------------------------------------- the filter
def test_the_window_keeps_cut_minus_days_up_to_but_not_including_the_cut():
    pool = [reply(t) for t in "abcdef"]
    stamps = [C - 1, C, C + 5 * DAY, C - 60 * DAY, C - 60 * DAY - 1, C - 30 * DAY]
    w = D.recent_window(pool, stamps, C, 60, min_replies=1)
    assert w.replies == [["a"], ["d"], ["f"]]                          # the cut itself, after it, and a second too old: out
    assert (w.days, w.asked, w.pool, w.warning) == (60, 60, 4, "")     # `pool` counts the pre-cut ones only
    assert [r[0] for r in D.recent_window(pool, stamps, C, 1, min_replies=1).replies] == ["a"]      # a 1 day window
    assert [r[0] for r in D.recent_window(pool, stamps, C, 31, min_replies=1).replies] == ["a", "f"]
    assert w.info() == {"asked_days": 60, "days": 60, "replies": 3, "pool_replies": 4, "widened": False, "warning": ""}


def test_an_empty_window_asks_for_more_instead_of_returning_nothing():
    w = D.recent_window([reply("a")] * 3, [C - 100 * DAY] * 3, C, 10, min_replies=1)
    assert len(w.replies) == 3 and w.days == 160 and "only 0 real replies in the 10 days" in w.warning and "widened to 160 days" in w.warning


# ---------------------------------------------------------------------------------------------- the fallback
def test_too_few_replies_widen_the_window_by_doubling_with_a_warning():
    pool = [reply(f"r{k}") for k in range(1, 101)]
    stamps = [C - k * DAY for k in range(1, 101)]                      # one a day, the newest a day before the cut
    w = D.recent_window(pool, stamps, C, 10, min_replies=25)
    assert w.days == 40 and len(w.replies) == 40 and w.asked == 10     # 10 days has 10, 20 days has 20, 40 days has 40
    assert w.warning == "only 10 real replies in the 10 days before the cut (want 25): widened to 40 days"
    assert w.info()["widened"] and "last 40 days" in w.describe()
    ok = D.recent_window(pool, stamps, C, 30, min_replies=25)          # enough: no widening, no warning
    assert ok.days == 30 and len(ok.replies) == 30 and ok.warning == ""


def test_a_history_too_short_for_the_minimum_is_used_whole_with_a_warning():
    pool, stamps = [reply(f"r{k}") for k in range(12)], [C - (k + 1) * DAY for k in range(12)]
    w = D.recent_window(pool, stamps, C, 5, min_replies=25)
    assert w.days is None and len(w.replies) == 12
    assert w.warning == "only 12 real replies before the cut in all (want 25): using all of them, not a recent window"
    assert "whole pre-cut history" in w.describe()


def test_zero_days_is_the_all_time_pool_and_a_pool_with_no_times_cannot_be_cut():
    pool = [reply("old"), reply("mid"), reply("new"), reply("held out")]
    stamps = [C - 900 * DAY, C - 100 * DAY, C - 1, C + DAY]
    w = D.recent_window(pool, stamps, C, 0)
    assert [r[0] for r in w.replies] == ["old", "mid", "new"] and w.days is None and w.warning == "" and w.pool == 3
    untimed = D.recent_window(pool, [], C, 60)                           # a character's lines have no times
    assert untimed.replies == pool and untimed.days is None and untimed.warning == ""


# ---------------------------------------------------------------------------------------------- no leak
def test_no_reply_from_the_cut_on_is_ever_in_the_window_however_it_widens():
    pool = [reply(f"pre{k}") for k in range(40)] + [reply(f"LEAK{k}") for k in range(40)]
    stamps = [C - (k + 1) * DAY for k in range(40)] + [C + k * DAY for k in range(40)]    # the second half starts AT the cut
    for days, floor in ((0, 1), (3, 1), (10, 1), (60, 1), (10_000, 1), (5, 100), (60, 100)):      # (a minimum of 100 forces the whole-pool fallback)
        w = D.recent_window(pool, stamps, C, days, min_replies=floor)
        assert w.replies and not any(r[0].startswith("LEAK") for r in w.replies), (days, floor)
        assert w.pool == 40


def test_the_window_in_a_real_run_holds_nothing_from_the_held_out_period(tmp_path):
    src = build_source(tmp_path)
    con = sqlite3.connect(src / "connor.sqlite3")
    con.execute("UPDATE persona_messages SET text = 'WOW ' || text || '!!!' WHERE author = 'me' AND ts >= ?", (CUTOFF,))
    con.commit()
    con.close()
    for extra in (("--calib-days", "10", "--calib-min", "5"), ("--calib-days", "60"), ("--calib-days", "0")):
        code, out, doc = dry(src, tmp_path / "_".join(extra), "--variants-file", "calibration", *extra)
        rt = doc["calibration"]["rates"]
        assert code == 0 and rt["exclaim"] == 0 and rt["all_lower"] == 1.0, extra       # no "WOW ...!!!" in the rates
        assert "WOW" not in out


# ---------------------------------------------------------------------------------------------- the numbers
def test_the_blocks_numbers_are_the_windows_not_the_all_time_pools():
    old, new = [["Sounds good."]] * 50, [["yeah ok"]] * 40
    pool, stamps = old + new, [C - 300 * DAY] * 50 + [C - 5 * DAY] * 40
    w = D.recent_window(pool, stamps, C, 60, min_replies=30)
    assert len(w.replies) == 40 and w.warning == ""
    r_all, r_win = cal.rates(pool), cal.rates(w.replies)
    assert r_all["end_punct"] == pytest.approx(50 / 90) and r_all["all_lower"] == pytest.approx(40 / 90)
    assert r_win["end_punct"] == 0 and r_win["all_lower"] == 1.0 and r_win["replies"] == 40
    text = cal.template(w.replies)
    assert "fewer than 1 in 100 messages end with punctuation" in text and "nearly all messages are all lowercase" in text
    assert "about 6 in 10 messages end with punctuation" in cal.template(pool)       # what the all-time pool would have said


def old_history_is_formal(src, days_before_cut: float = 20) -> None:
    """Every owner line from before CUTOFF - 20 days becomes capitalised and ends with a full stop: the old writer."""
    con = sqlite3.connect(src / "connor.sqlite3")
    con.execute("UPDATE persona_messages SET text = 'Old Capital Line.' WHERE author = 'me' AND ts < ?", (CUTOFF - days_before_cut * DAY,))
    con.commit()
    con.close()


def test_the_calibration_block_of_a_real_run_comes_from_the_window_and_zero_days_gives_the_old_pool(tmp_path):
    src = build_source(tmp_path)
    old_history_is_formal(src)
    code, out, win = dry(src, tmp_path / "w", "--variants-file", "calibration", "--calib-days", "10", "--calib-min", "5")
    assert code == 0
    c = win["calibration"]
    assert c["from_replies"] == win["recent_window"]["replies"] == c["window"]["replies"] == 10          # one a day, ten days
    assert c["window"]["days"] == 10 and not c["window"]["widened"] and win["recent_window"]["pool_replies"] > 10
    assert c["rates"]["end_punct"] == 0 and c["rates"]["all_lower"] == 1.0
    assert "fewer than 1 in 100 messages end with punctuation" in c["block"]
    assert "the last 10 days before the cut" in out and "10 of " in out and "WARNING" not in out
    code, out0, allt = dry(src, tmp_path / "a", "--variants-file", "calibration", "--calib-days", "0")
    assert code == 0 and allt["recent_window"]["days"] is None and allt["calibration"]["from_replies"] == allt["recent_window"]["pool_replies"]
    assert allt["calibration"]["rates"]["end_punct"] > 0.3 and allt["calibration"]["rates"]["all_lower"] < 0.7
    assert "WARNING" not in out0
    assert allt["calibration"]["block"] != c["block"]


def test_the_default_is_60_days_and_a_short_history_widens_with_a_printed_warning(tmp_path):
    assert cli.parse_args([]).calib_days == 60 and cli.parse_args([]).calib_min == 300
    src = build_source(tmp_path)
    code, out, doc = dry(src, tmp_path / "a", "--variants-file", "calibration")           # the fixture has 60 pre-cut replies, not 300
    rw = doc["recent_window"]
    assert code == 0 and rw["asked_days"] == 60 and rw["days"] is None and rw["widened"] and rw["replies"] == rw["pool_replies"]
    assert re.search(r"WARNING: only \d+ real replies before the cut in all \(want 300\)", out)
    assert "recent window (--calib-days 60, --calib-min 300)" in out and "calibration block" in out
    assert doc["calibration"]["from_replies"] == rw["replies"]
    code, out, doc = dry(src, tmp_path / "b", "--calib-min", "10")                         # no calibration config: the window is still reported
    assert code == 0 and doc["calibration"] is None and doc["recent_window"]["days"] == 60 and "WARNING" not in out
    for bad in (("--calib-days", "-1"), ("--calib-min", "0")):
        lines: list[str] = []
        assert cli.main(argv(src, tmp_path / bad[0], *bad), client_factory=lambda m: fakes.Forbidden(), say=lines.append) == 2
        assert lines and not (tmp_path / bad[0] / "out").exists()                           # refused before anything was built


def test_the_dry_run_prints_the_window_the_count_the_block_and_the_drift_without_text(tmp_path):
    src = build_source(tmp_path)
    old_history_is_formal(src)
    code, out, doc = dry(src, tmp_path / "a", "--variants-file", "calibration", "--repeat", "2", "--calib-days", "10", "--calib-min", "5")
    assert code == 0
    i_win, i_block, i_drift = (out.index(x) for x in ("recent window (--calib-days 10", "calibration block, appended", "drift, chat features"))
    assert i_win < i_block < i_drift
    assert "10 of " in out[i_win:i_win + 200] and "## How {me} actually texts" in out[i_block:i_drift]
    rows = {m.group(1): [float(x) for x in m.groups()[1:]] for m in re.finditer(r"^  (\w+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)$", out[i_drift:], re.M)}
    assert set(rows) == set(sty.SURFACE_FEATURES)
    assert rows["end_punct"][1] == 0 and rows["end_punct"][0] > 0.3 and rows["all_lower"][1] == 1.0     # all-time, window, held-out
    assert doc["drift"]["end_punct"]["window"] == 0 and doc["drift"]["end_punct"]["all_time"] == pytest.approx(rows["end_punct"][0], abs=5e-4)
    assert "tk0" not in out and "Old Capital" not in out and "WOW" not in out


# ---------------------------------------------------------------------------------------------- the bootstrap noise
def test_the_bootstrap_noise_is_resampled_from_the_window_not_the_whole_pool():
    old, new = [["Sounds good."]] * 30 + [["Sure."]] * 30, [["yeah ok"], ["ok"], ["lol"], ["ok."]] * 15
    truth = new[:12]
    runs = {"a": [new[12:24]], "b": [old[:12]]}
    rep = gap.report(truth, runs, old + new, seed=3, reps=100, noise_pool=new)
    assert rep["noise_sd"] == gap.noise(new, 12, 100, 3).sd
    assert rep["noise_sd"] != gap.noise(old + new, 12, 100, 3).sd
    assert rep["noise_replies"] == 60 and rep["pool_replies"] == 120
    assert gap.report(truth, runs, old + new, seed=3, reps=100)["noise_sd"] == gap.noise(old + new, 12, 100, 3).sd      # no window: the whole pool
    assert rep["reference"]["mean"] == pytest.approx(gap.report(truth, runs, new, seed=3, reps=100)["reference"]["mean"])


def test_the_gap_noise_of_a_real_run_is_the_windows(tmp_path):
    src = build_source(tmp_path)
    old_history_is_formal(src)
    got = {}
    for days in ("10", "0"):
        lines: list[str] = []
        assert cli.main(argv(src, tmp_path / days, "--fake", "--calib-days", days, "--calib-min", "5"), say=lines.append) == 0
        doc = json.loads(next((tmp_path / days / "out").glob("results-*-fake.json")).read_text(encoding="utf-8"))
        got[days] = doc["scores"]["gap"]
    assert got["10"]["noise_replies"] == 10 and got["0"]["noise_replies"] == got["0"]["pool_replies"] > 10
    assert got["10"]["noise_sd"]["end_punct"] == pytest.approx(gap.SD_FLOOR * 0.1)       # all ten replies are alike: the floor
    assert got["0"]["noise_sd"]["end_punct"] > 0.03                                      # the old formal lines are in the resamples
    assert got["10"]["pool_replies"] == got["0"]["pool_replies"]                         # the yardstick pool is the same either way


# ---------------------------------------------------------------------------------------------- the drift table
def test_drift_sets_the_three_samples_side_by_side():
    pool = [["Old one."]] * 30 + [["new one"]] * 10
    d = gap.drift(pool, pool[30:], [["new one!"]] * 5)
    assert set(d) == set(sty.SURFACE_FEATURES)
    assert d["end_punct"] == {"all_time": pytest.approx(0.75), "window": 0.0, "held_out": 1.0}
    assert d["exclaim"] == {"all_time": 0.0, "window": 0.0, "held_out": 1.0}
    assert d["all_lower"] == {"all_time": pytest.approx(0.25), "window": 1.0, "held_out": 1.0}


def test_the_report_has_a_drift_table_of_every_feature_and_the_window_in_its_words(tmp_path):
    pool = [["Old one."]] * 30 + [["new one"]] * 10
    truth, outs = [["new one!"]] * 8, [["new one"]] * 8
    res = scoring.score(truth, {"a": outs}, pool, reps=20, elo_rounds=5, noise_pool=pool[30:])
    meta = {"kind": "fake", "calibration": True, "calib_window": {"days": 60, "replies": 10}}
    md = scoring.markdown(meta, res, None)
    sec = md[md.index("### Drift: how the owner's style changed"):md.index("## Not used for ranking")]
    assert "| feature | all-time pool | recent window | real held-out |" in sec
    assert "| end_punct | 0.750 | 0.000 | 1.000 |" in sec and "| exclaim | 0.000 | 0.000 | 1.000 |" in sec
    assert len(re.findall(r"^\| \w+ \| [\d.]+ \| [\d.]+ \| [\d.]+ \|$", sec, re.M)) == len(sty.SURFACE_FEATURES)
    assert "all 40 of the owner's real replies" in sec and "the 10 of the recent window (the last 60 days before the cut" in sec
    assert "calibration block" in sec and "the last 60 days before the cut" in md[:md.index("## Feature gap")]
    assert "the last 60 days before the cut" in md[md.index("## Feature gap"):md.index("### Chat features")]
    plain = scoring.markdown({"kind": "fake"}, scoring.score(truth, {"a": outs}, pool, reps=20, elo_rounds=5), None)       # no window given
    assert "whole history before the cut" in plain and "| end_punct | 0.750 | 0.750 | 1.000 |" in plain


def test_the_report_of_a_real_fake_run_shows_the_drift_and_no_text(tmp_path):
    src = build_source(tmp_path)
    old_history_is_formal(src)
    lines: list[str] = []
    assert cli.main(argv(src, tmp_path, "--fake", "--variants-file", "calibration", "--repeat", "2", "--calib-days", "10", "--calib-min", "5"),
                    say=lines.append) == 0
    md = next((tmp_path / "out").glob("report-*-fake.md")).read_text(encoding="utf-8")
    sec = md[md.index("### Drift: how the owner's style changed"):md.index("## Not used for ranking")]
    row = re.search(r"^\| end_punct \| ([\d.]+) \| ([\d.]+) \| ([\d.]+) \|$", sec, re.M)
    assert row and float(row.group(2)) == 0 and float(row.group(1)) > 0.3
    assert "the last 10 days before the cut" in md and "tk0" not in md and "Old Capital" not in md
    assert any("recent window (--calib-days 10" in x for x in lines)
