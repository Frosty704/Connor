"""persona_bench end to end on synthetic data and stand-in clients: held-out lines stay out of every prompt, the
configurations really differ, the dry run never calls a client, a real run is gated and capped, and the cost
estimate adds up."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from pb_helpers import ALEX, CONNOR_OLD, DAY, N_EX, NOW, SAM, SENSITIVE, PROFILE_MARK, CARD_MARK, build_source, friend_of, tk

from persona_bench import cli
from persona_bench import configs as cfgs
from persona_bench import dataset as D
from persona_bench import fakes
from persona_bench import harness as H

CUTOFF = NOW - 30 * DAY


def tree_hash(root: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        if p.is_file():
            h.update(str(p.relative_to(root)).encode())
            h.update(p.read_bytes())
    return h.hexdigest()


async def plan(src: Path, work: Path, configs=None, *, skip_cut: bool = False):
    """What cli.run does up to the estimate, returning what the tests look at."""
    sb = H.Sandbox(src, work).build()
    conn = sb.conn()
    prefixes = H.friend_prefixes(sb.data / "settings.json")
    D.mark_connor(conn, prefixes)
    data = D.build_dataset(conn, cutoff=CUTOFF, n=60, seed=1, prefixes=prefixes, topic_check=lambda t: "hospital" in t)
    conn.close()
    if not skip_cut:
        sb.cut(CUTOFF)
    with sb.use():
        from connor.modules.discord.persona import search, store
        store.ensure_schema()
        search.ensure_index(False)
        svc, core = await H.make_service(sb.data / "settings.json")
        base = H.baseline_patch(svc)
        records: list[dict] = []
        with H.no_network():
            rows = await H.replay(svc, data, configs or cfgs.builtin(), lambda c, case: H.Probe(H.Canned(H.CANNED_REPLY), records),
                                  base=base, seed=1)
        idx = await asyncio.to_thread(svc._index_sync)
    sconn = sb.conn()
    try:
        leak = H.leaks(sconn, records, {c.id: c for c in data.cases}, data)
    finally:
        sconn.close()
    sb.close()
    return records, data, rows, idx, leak


def held_tokens(data: D.Dataset, from_case: int) -> list[str]:
    """The unique token of the owner's reply (the truth) of every case from `from_case` on, this one included."""
    return [c.reference[0].split()[0].lower() for c in data.cases[from_case:]]


def test_held_out_lines_never_reach_a_prompt_or_the_index(tmp_path):
    src = build_source(tmp_path)
    records, data, rows, idx, leak = asyncio.run(plan(src, tmp_path / "w"))
    assert len(data.cases) > 10 and len(records) == len(data.cases) * 4
    order = {c.id: n for n, c in enumerate(data.cases)}
    for r in records:
        for tok in held_tokens(data, order[r["case"]]):                   # this case's truth and every later one's
            assert tok not in r["text"], f"{tok} reached the prompt for case {order[r['case']]} ({r['config']})"
    assert max(p.ts for p in idx.pairs) < CUTOFF                         # nothing from the held-out period is searchable
    flat = " ".join(" ".join(p.reply) for p in idx.pairs)
    assert tk(2 * CONNOR_OLD + 1) not in flat                            # and Connor's own line isn't a style example
    assert leak[1] == 0                                                  # the detector's own verdict: nothing unexplained


def test_the_check_can_fail_without_the_cut(tmp_path):
    """Break it on purpose: skip deleting the held-out period, and the same check must catch the leak."""
    src = build_source(tmp_path)
    records, data, rows, idx, leak = asyncio.run(plan(src, tmp_path / "w", skip_cut=True))
    assert leak[1] > 0                                                   # and the leak detector fires too
    order = {c.id: n for n, c in enumerate(data.cases)}
    leaked = [r for r in records if any(t in r["text"] for t in held_tokens(data, order[r["case"]]))]
    assert leaked, "the leak check has no teeth"
    assert max(p.ts for p in idx.pairs) >= CUTOFF


def test_the_configurations_really_differ(tmp_path):
    src = build_source(tmp_path)
    records, data, rows, idx, leak = asyncio.run(plan(src, tmp_path / "w"))
    by: dict[str, list[str]] = {}
    for r in records:
        by.setdefault(r["config"], []).append(r["text"])
    a, b, c, d = (by[n] for n in ("a_full", "b_card", "c_examples_only", "d_bare"))
    assert all(PROFILE_MARK in t and CARD_MARK not in t for t in a)
    assert all(CARD_MARK in t and PROFILE_MARK not in t for t in b)
    assert all(PROFILE_MARK not in t and CARD_MARK not in t for t in c + d)
    assert any("likes games" in t for t in a) and any("likes games" in t for t in b)                # alex's notes ride on a and b
    assert not any("likes games" in t for t in c + d)
    assert any("example 1" in t for t in a + b + c) and not any("example 1" in t for t in d)        # d has no retrieved examples
    assert not any("measured - follow" in t for t in c + d)                                           # no laughter/emoji guidance
    assert all(len(x) < len(y) for x, y in zip(d, c)) and sum(map(len, a)) > sum(map(len, d))
    # the rules are in every configuration: the same real code built them
    assert all("## output" in t for t in a + b + c + d)
    used = {(r.config, r.profile_used, r.detail_used) for r in rows if r.ran}
    assert ("a_full", "me", "full") in used and ("b_card", "me", "card") in used


def test_patch_targets_exist_and_a_missing_one_is_loud():
    assert cfgs.check_patch_targets() == []
    cfgs.PATCHES["bogus"] = [("connor.personas.voice", "", "no_such_function", lambda *a: "")]
    try:
        assert cfgs.check_patch_targets() == ["bogus: connor.personas.voice.no_such_function"]
        with pytest.raises(RuntimeError, match="is gone"):
            with cfgs.patched(("bogus",)):
                pass
    finally:
        del cfgs.PATCHES["bogus"]


def test_config_file_and_validation(tmp_path):
    f = tmp_path / "c.json"
    f.write_text(json.dumps([{"name": "x", "profile": "someone", "surface": {"detail": "card"}, "patches": ["no_friend_notes"], "effort": "low"}]))
    (c,) = cfgs.load_file(f)
    assert c.surface == {"profile": "someone", "detail": "card"} and c.settings_patch()["modules"]["discord"]["persona_effort"] == "low"
    for bad in ({"name": "y", "nope": 1}, {"name": "y", "patches": ["zzz"]}, {"name": "y", "surface": {"zzz": 1}}, {"surface": {"detail": "x"}}):
        with pytest.raises(ValueError):
            cfgs.from_dict(bad)
    with pytest.raises(ValueError):
        cfgs.builtin(["zzz"])
    assert [c.name for c in cfgs.builtin(["a", "d"])] == ["a_full", "d_bare"]


# ---------------------------------------------------------------------------------------------- the command line
def argv(src: Path, tmp: Path, *extra: str) -> list[str]:
    return ["--data", str(src), "--out-dir", str(tmp / "out"), "--work-dir", str(tmp / "work"), "--now", str(NOW), "--n", "20",
            "--reps", "10", "--elo-rounds", "10", "--pool-rows", "5000", *extra]


class Tripwire:
    """Every way to make a real client, replaced by one that fails the test."""

    def __init__(self, monkeypatch):
        from connor import llm
        self.hits = 0

        def boom(*a, **k):
            self.hits += 1
            raise AssertionError("a real client was asked for")
        monkeypatch.setattr(llm, "get_client", boom)
        monkeypatch.setattr(H, "real_client", boom)


def test_dry_run_never_calls_a_client_and_changes_nothing(tmp_path, monkeypatch):
    src = build_source(tmp_path)
    trip = Tripwire(monkeypatch)
    before = tree_hash(src)
    forbidden = fakes.Forbidden()
    lines: list[str] = []
    code = cli.main(argv(src, tmp_path), client_factory=lambda model: forbidden, say=lines.append)
    out = "\n".join(lines)
    assert code == 0 and trip.hits == 0 and forbidden.calls == 0
    assert "DRY RUN: no model call was made" in out
    assert tree_hash(src) == before                                       # the data folder is untouched
    files = sorted(p.name for p in (tmp_path / "out").iterdir())
    assert any(f.startswith("dataset-") for f in files) and any(f.startswith("dryrun-") for f in files)
    assert not any(f.startswith(("results-", "report-")) for f in files)
    assert not (tmp_path / "work").exists()                               # the temporary copy is gone
    for needle in ("a_full", "b_card", "c_examples_only", "d_bare", "upper $", "Connor-sent lines excluded", "(must be 0)"):
        assert needle in out
    assert "tk0" not in out and ALEX not in out                           # no message text, no name
    plan_doc = json.loads(next((tmp_path / "out").glob("dryrun-*.json")).read_text())
    assert plan_doc["unexplained"] == 0 and plan_doc["total_usd_upper"] > 0 and set(plan_doc["estimate"]) >= {"a_full", "d_bare"}
    assert plan_doc["estimate"]["a_full"]["usd_upper"] > plan_doc["estimate"]["d_bare"]["usd_upper"]


def test_fake_run_scores_and_reports_without_printing_text(tmp_path, monkeypatch):
    src = build_source(tmp_path)
    trip = Tripwire(monkeypatch)
    lines: list[str] = []
    code = cli.main(argv(src, tmp_path, "--fake"), say=lines.append)
    out = "\n".join(lines)
    assert code == 0 and trip.hits == 0
    assert "FAKE" in out and "owner vs owner" in out
    assert "tk0" not in out
    md = next((tmp_path / "out").glob("report-*-fake.md")).read_text(encoding="utf-8")
    assert "FAKE MODEL OUTPUT" in md and "Style Elo" in md and "tk0" not in md
    doc = json.loads(next((tmp_path / "out").glob("results-*-fake.json")).read_text(encoding="utf-8"))
    assert doc["meta"]["fake"] and len(doc["rows"]) == len(doc["cases"]) * 4
    by = {s["name"]: s["mean"] for s in doc["scores"]["configs"]}
    assert by["a_full"] < by["b_card"] or by["a_full"] < by["c_examples_only"]       # owner-like fake beats the bland / shouty ones


def test_a_real_run_needs_run_and_a_cap_above_the_estimate(tmp_path, monkeypatch):
    src = build_source(tmp_path)
    calls = []

    def factory(model):
        calls.append(model)
        return fakes.FakeModel(lambda: ["ok"])
    lines: list[str] = []
    assert cli.main(argv(src, tmp_path / "a", "--max-usd", "5"), client_factory=factory, say=lines.append) == 0     # no --run: dry
    assert calls == []
    lines.clear()
    assert cli.main(argv(src, tmp_path / "b", "--run", "--max-usd", "0.0001"), client_factory=factory, say=lines.append) == 2
    assert calls == [] and any("REFUSED" in x and "not under the cap" in x for x in lines)
    lines.clear()
    assert cli.main(argv(src, tmp_path / "c", "--run", "--fake"), client_factory=factory, say=lines.append) == 2
    assert calls == []


def test_a_real_run_with_a_stand_in_client_prints_the_estimate_first_and_writes_results(tmp_path):
    src = build_source(tmp_path)
    made = []

    def factory(model):
        made.append(str(model))
        return fakes.FakeModel(lambda: ["yeah sure"])
    lines: list[str] = []
    code = cli.main(argv(src, tmp_path, "--run", "--max-usd", "5", "--configs", "a,d"), client_factory=factory, say=lines.append)
    assert code == 0 and made == ["claude-haiku-5-5"]                      # one client, for the owner's reply model
    i_est = next(i for i, x in enumerate(lines) if "upper $" in x)
    i_run = next(i for i, x in enumerate(lines) if "REAL RUN" in x)
    assert i_est < i_run                                                   # the estimate comes first
    doc = json.loads(next((tmp_path / "out").glob("results-*-live.json")).read_text(encoding="utf-8"))
    assert doc["meta"]["kind"] == "live" and doc["meta"]["calls"] == 40   # 20 cases x 2 configurations, each a metered call
    assert all(r["messages"] == ["yeah sure"] for r in doc["rows"])


def test_the_spend_cap_stops_a_run_and_marks_it_partial(tmp_path):
    src = build_source(tmp_path)

    class Expensive:
        def __init__(self):
            self.messages = self

        async def create(self, **kw):
            usage = NS(input_tokens=90_000, cache_creation_input_tokens=0, cache_read_input_tokens=0, output_tokens=0)
            return NS(content=[NS(type="text", text=fakes.reply_json(["ok"]))], usage=usage, stop_reason="end_turn")
    lines: list[str] = []
    code = cli.main(argv(src, tmp_path, "--run", "--max-usd", "0.05", "--configs", "a"), client_factory=lambda m: Expensive(), say=lines.append)
    assert code == 3 and any("STOPPED at the spend cap" in x for x in lines)
    spent = next(x for x in lines if x.startswith("spent $"))
    assert "in 6 calls" in spent                                          # $0.009 each: the seventh is refused at the $0.05 cap


def test_judge_is_off_unless_asked_for_and_never_runs_without_a_client(tmp_path):
    src = build_source(tmp_path)
    lines: list[str] = []
    cli.main(argv(src, tmp_path / "a", "--fake", "--configs", "a,d"), say=lines.append)
    md = next((tmp_path / "a" / "out").glob("report-*-fake.md")).read_text(encoding="utf-8")
    assert "Blind judge" not in md and not any("judge" in x and "$" in x for x in lines)
    lines.clear()
    cli.main(argv(src, tmp_path / "b", "--fake", "--judge", "--configs", "a,d"), say=lines.append)
    md = next((tmp_path / "b" / "out").glob("report-*-fake.md")).read_text(encoding="utf-8")
    assert "Blind judge" in md and any(x.startswith("judge") for x in lines)


# ---------------------------------------------------------------------------------------------- cost
def test_the_estimate_adds_up():
    from connor import llm
    p = H.Pricing()
    model = llm.ref("anthropic", "claude-haiku-5-5")
    one, unpriced = p.cost(model, 1000, 500, 100)
    assert not unpriced and one == pytest.approx((1000 * 0.125 + 500 * 0.10 + 100 * 0.50) / 1e6)
    rec = {"kind": "reply", "model": model, "cached": 1000, "fresh": 500, "out": 100, "cache_key": 7}
    e = H.estimate([rec, dict(rec)], p)
    assert e.calls == 2 and e.cached == 2000
    assert e.usd == pytest.approx(2 * one * H.RETRY_MARGIN)
    read, _ = p.cost(model, 1000, 500, 100, cache_read=True)
    assert e.usd_cached == pytest.approx((one + read) * H.RETRY_MARGIN) and e.usd_cached < e.usd
    assert e.usd_high > e.usd
    other = dict(rec, model=llm.ref("ollama", "some-local-model"))
    assert H.estimate([other], p).unpriced == {"some-local-model"}
    assert H.est_tokens("x" * 400) == 100 and H.est_tokens("") == 0


def test_refusal_gate():
    free = H.Estimate(usd=1.0)
    assert "--run not given" in H.refusal(False, 5, free)
    assert H.refusal(True, None, free) and H.refusal(True, 0, free)
    assert "not under the cap" in H.refusal(True, 1.0, free)
    assert H.refusal(True, 1.5, free) == ""
    assert "no list price" in H.refusal(True, 9, H.Estimate(usd=0.1, unpriced={"x"}))


def test_a_probe_refuses_a_missing_client():
    with pytest.raises(RuntimeError):
        H.Probe(None, [])


# ---------------------------------------------------------------------------------------------- a character profile
def test_a_character_is_scored_against_its_own_held_out_lines(tmp_path, monkeypatch):
    src = build_source(tmp_path)
    prof = src / "persona" / "profiles" / "chara"
    prof.mkdir(parents=True)
    (prof / "profile.json").write_text(json.dumps({"id": "chara", "name": "Chara", "kind": "character", "speaks_as": "Chara"}))
    (prof / "master.md").write_text("Chara is a brisk, dry sailor who talks in short lines.")
    rows = [{"context": f"question {i} about the tide", "line": f"zx{i:03d}y brisk answer number {i}"} for i in range(30)]
    (prof / "examples.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    trip = Tripwire(monkeypatch)
    lines: list[str] = []
    code = cli.main(argv(src, tmp_path, "--character", "chara", "--fake", "--keep-work", "--n", "5"), say=lines.append)
    assert code == 0 and trip.hits == 0
    head, cases = D.read_dataset(next((tmp_path / "out").glob("dataset-*.jsonl")))
    assert head["source"] == "character" and len(cases) == 5
    kept = (tmp_path / "work" / "data" / "persona" / "profiles" / "chara" / "examples.jsonl").read_text()
    for c in cases:
        assert c["reference"][0] not in kept                                  # the held-out lines are gone from what the profile can retrieve
    assert "chara_full" in "\n".join(lines) and "FAKE" in "\n".join(lines)
    assert (src / "persona" / "profiles" / "chara" / "examples.jsonl").read_text().count("zx") == 30      # the real file is untouched


# ---------------------------------------------------------------------------------------------- variants (per-configuration keys)
def test_variant_specs_parse_validate_and_convert():
    spec = cfgs.parse_spec("name=a,profile=me,detail=card,examples=0,anchors=2,strength=light,note=short,effort=medium,thinking=1,"
                           "provider=anthropic,model=claude-sonnet-5-5,safety=unfiltered,mode=draft,patches=no_friend_notes+no_older_moments,"
                           "drop_friend_notes=1")
    a = cfgs.from_dict(spec)
    assert a.surface == {"profile": "me", "detail": "card", "examples": 0, "anchors": 2, "strength": "light", "note": "short"}
    assert (a.effort, a.thinking, a.provider, a.model, a.safety, a.mode) == ("medium", True, "anthropic", "claude-sonnet-5-5", "unfiltered", "draft")
    assert a.patches == ("no_friend_notes", "no_older_moments") and a.drop_friend_notes is True
    d = a.settings_patch()["modules"]["discord"]
    assert d["persona_safety"] == "unfiltered" and d["persona_thinking"] is True and d["surface"]["examples"] == 0
    b = cfgs.from_dict(cfgs.parse_spec("name=b,thinking=off"))
    assert b.thinking is False and b.mode is None and b.safety is None and b.surface == {}      # left out = the owner's own
    assert b.settings_patch()["modules"]["discord"] == {"persona_thinking": False}
    nested = cfgs.from_dict({"name": "n", "surface": {"detail": "card", "examples": 3}, "examples": 5})
    assert nested.surface == {"detail": "card", "examples": 5}                                   # a flat key beats the nested one


@pytest.mark.parametrize("bad", ["name=a,flavour=x", "name=a,detail=huge", "name=a,examples=99", "name=a,examples=-1", "name=a,examples=x",
                                 "name=a,anchors=4", "name=a,strength=max", "name=a,effort=extreme", "name=a,safety=off", "name=a,mode=live",
                                 "name=a,name_mode=both", "name=a,patches=zzz", "nope"])
def test_a_bad_variant_is_refused(bad):
    with pytest.raises(ValueError):
        cfgs.from_dict(cfgs.parse_spec(bad))


def test_variant_names_must_differ_and_files_take_a_list_or_a_dict(tmp_path):
    with pytest.raises(ValueError, match="given twice"):
        cfgs.ensure_unique([cfgs.Config("x"), cfgs.Config("x")])
    f = tmp_path / "v.json"
    f.write_text(json.dumps({"variants": [{"name": "x", "anchors": 2}, {"name": "y", "effort": "high"}]}), encoding="utf-8")
    assert [(c.name, c.surface, c.effort) for c in cfgs.load_file(f)] == [("x", {"anchors": 2}, None), ("y", {}, "high")]
    f.write_text(json.dumps([{"name": "x"}, {"name": "x"}]), encoding="utf-8")
    with pytest.raises(ValueError):
        cfgs.load_file(f)
    f.write_text(json.dumps({"variants": 3}), encoding="utf-8")
    with pytest.raises(ValueError):
        cfgs.load_file(f)


def test_the_shipped_variants_files_load_by_bare_name_and_basic_is_the_four_builtins():
    assert [c.name for c in cfgs.load_file("regression")] == ["current_full", "thinking_on", "examples_only", "no_laugh_emoji_guidance"]
    reg = {c.name: c for c in cfgs.load_file("regression.json")}
    assert reg["current_full"].thinking is None and reg["current_full"].patches == () and reg["current_full"].surface["detail"] == "full"
    assert reg["thinking_on"].thinking is True and reg["thinking_on"].patches == ()
    assert reg["examples_only"].patches == cfgs._no_profile() and reg["examples_only"].drop_friend_notes
    assert reg["no_laugh_emoji_guidance"].patches == ("no_style_guidance",) and not reg["no_laugh_emoji_guidance"].drop_friend_notes
    assert cfgs.load_file("basic") == list(cfgs.BUILTIN)
    assert cfgs.check_patch_targets() == []                                        # every patch the files name still has a target
    with pytest.raises(ValueError, match="built-in: ablation, basic, calibration, final, regression, vocab"):
        cfgs.load_file("no_such_variants")


def test_variants_resolve_to_the_settings_the_reply_path_reads_and_each_starts_from_the_owners(tmp_path):
    src = build_source(tmp_path)
    sb = H.Sandbox(src, tmp_path / "w").build()
    a = cfgs.from_dict(cfgs.parse_spec("name=a,detail=card,examples=0,anchors=0,effort=medium,thinking=1,model=claude-sonnet-5-5,"
                                       "safety=unfiltered,mode=draft,strength=light,note=hello"))
    b = cfgs.from_dict(cfgs.parse_spec("name=b"))

    async def go():
        with sb.use():
            svc, _ = await H.make_service(sb.data / "settings.json")
            base = H.baseline_patch(svc)
            out = []
            for c in (a, b, a):
                H.apply_config(svc, base, c)
                out.append((H.effective(svc, c, "auto"), svc.unfiltered))
            return out
    try:
        (ea, ua), (eb, ub), (ea2, _) = asyncio.run(go())
    finally:
        sb.close()
    assert (ea["detail"], ea["examples"], ea["anchors"], ea["effort"], ea["thinking"], ea["model"], ea["safety"], ea["mode"],
            ea["strength"], ea["note"]) == ("card", 0, 0, "medium", True, "claude-sonnet-5-5", "unfiltered", "draft", "light", True)
    assert ua is True
    assert (eb["detail"], eb["examples"], eb["effort"], eb["thinking"], eb["model"], eb["safety"], eb["mode"], eb["note"]) == \
        ("full", 8, "low", False, "claude-haiku-5-5", "safe", "auto", False)      # the owner's settings again, nothing left over from a
    assert ub is False and ea2 == ea


def test_a_configurations_mode_beats_the_runs_and_a_missing_client_is_loud(tmp_path):
    src = build_source(tmp_path)
    sb = H.Sandbox(src, tmp_path / "w").build()
    conn = sb.conn()
    D.mark_connor(conn)
    data = D.build_dataset(conn, cutoff=CUTOFF, n=4, seed=1, topic_check=lambda t: "hospital" in t)
    conn.close()
    sb.cut(CUTOFF)
    drafts = cfgs.from_dict({"name": "d", "mode": "draft"})
    autos = cfgs.from_dict({"name": "a", "mode": "auto"})
    plain = cfgs.from_dict({"name": "p"})

    async def go(default_mode):
        with sb.use():
            from connor.modules.discord.persona import search, store
            store.ensure_schema()
            search.ensure_index(False)
            svc, _ = await H.make_service(sb.data / "settings.json")
            seen = []
            real = svc.generate

            async def spy(friend, ctx, incoming, **kw):
                seen.append(friend.auto_reply)
                return await real(friend, ctx, incoming, **kw)
            svc.generate = spy
            with H.no_network():
                await H.replay(svc, data, [drafts, autos, plain], lambda c, case: H.Probe(H.Canned(H.CANNED_REPLY), []),
                               base=H.baseline_patch(svc), mode=default_mode, seed=1)
                with pytest.raises(RuntimeError, match="no client"):
                    await H.replay(svc, data, [plain], lambda c, case: None, base=H.baseline_patch(svc), seed=1)
            return seen[:3]
    try:
        assert asyncio.run(go("auto")) == [False, True, True]                     # draft, auto, and the run's default (auto)
        assert asyncio.run(go("draft")) == [False, True, False]                   # the run's default only where a configuration has none
    finally:
        sb.close()


# ---------------------------------------------------------------------------------------------- variants on the command line
def dry(src: Path, tmp: Path, *extra: str):
    lines: list[str] = []
    code = cli.main(argv(src, tmp, *extra), client_factory=lambda model: fakes.Forbidden(), say=lines.append)
    plans = sorted((tmp / "out").glob("dryrun-*.json"))
    return code, "\n".join(lines), json.loads(plans[-1].read_text()) if plans else None


def test_regression_variants_file_dry_run_shows_four_variants_and_prices_thinking_higher(tmp_path):
    src = build_source(tmp_path)
    code, out, plan_doc = dry(src, tmp_path, "--variants-file", "regression")
    assert code == 0 and "DRY RUN" in out
    assert [c["name"] for c in plan_doc["configs"]] == ["current_full", "thinking_on", "examples_only", "no_laugh_emoji_guidance"]
    eff = {c["name"]: c for c in plan_doc["configs"]}
    assert eff["current_full"]["thinking"] is False and eff["thinking_on"]["thinking"] is True
    est = plan_doc["estimate"]
    assert est["thinking_on"]["usd_upper"] > est["current_full"]["usd_upper"]          # the thinking allowance is in the output estimate
    assert est["examples_only"]["usd_upper"] < est["current_full"]["usd_upper"]        # no master text, no notes
    assert est["no_laugh_emoji_guidance"]["usd_upper"] <= est["current_full"]["usd_upper"]
    assert est["no_laugh_emoji_guidance"]["calls"] == est["current_full"]["calls"]
    for name in ("current_full", "thinking_on", "examples_only", "no_laugh_emoji_guidance", "thinking True", "safety safe, auto"):
        assert name in out
    assert "tk0" not in out and ALEX not in out and SAM not in out


def test_the_basic_variants_file_is_the_four_builtin_configurations_and_costs_the_same(tmp_path):
    src = build_source(tmp_path)
    _, _, built_in = dry(src, tmp_path / "a")
    _, _, basic = dry(src, tmp_path / "b", "--variants-file", "basic")
    assert [c["name"] for c in basic["configs"]] == ["a_full", "b_card", "c_examples_only", "d_bare"]
    assert basic["estimate"] == built_in["estimate"] and basic["configs"] == built_in["configs"]


def test_variant_flags_combine_and_names_must_differ(tmp_path):
    src = build_source(tmp_path)
    code, out, plan_doc = dry(src, tmp_path / "a", "--variant", "name=x,detail=card", "--variant", "name=y,examples=0,anchors=0,mode=draft")
    assert code == 0 and [c["name"] for c in plan_doc["configs"]] == ["x", "y"]            # variants alone replace the built-ins
    assert plan_doc["configs"][1]["examples"] == 0 and plan_doc["configs"][1]["mode"] == "draft" and plan_doc["configs"][0]["mode"] == "auto"
    code, _, plan_doc = dry(src, tmp_path / "b", "--configs", "a", "--variant", "name=x,thinking=1")
    assert code == 0 and [c["name"] for c in plan_doc["configs"]] == ["a_full", "x"]
    for tag, extra in (("c", ["--variant", "name=x", "--variant", "name=x"]), ("d", ["--variant", "name=x,examples=99"]),
                       ("e", ["--variants-file", "no_such_variants"]), ("f", ["--configs", "a", "--character", "someone"])):
        lines: list[str] = []
        assert cli.main(argv(src, tmp_path / tag, *extra), client_factory=lambda m: fakes.Forbidden(), say=lines.append) == 2
        assert lines and not (tmp_path / tag / "out").exists()                              # refused before anything was built or written


def test_live_is_an_alias_of_run_and_nothing_spends_without_it(tmp_path):
    src = build_source(tmp_path)
    assert cli.parse_args(["--live"]).run is True and cli.parse_args(["--run"]).run is True and cli.parse_args([]).run is False
    made, lines = [], []

    def factory(model):
        made.append(str(model))
        return fakes.FakeModel(lambda: ["yeah sure"])
    assert cli.main(argv(src, tmp_path / "a", "--live", "--max-usd", "0.0001", "--configs", "d"), client_factory=factory, say=lines.append) == 2
    assert made == [] and any("REFUSED" in x and "not under the cap" in x for x in lines)
    lines.clear()
    assert cli.main(argv(src, tmp_path / "b", "--live", "--max-usd", "5", "--variant", "name=t,thinking=1"), client_factory=factory,
                    say=lines.append) == 0
    assert made == ["claude-haiku-5-5"] and any("REAL RUN" in x for x in lines)
    doc = json.loads(next((tmp_path / "b" / "out").glob("results-*-live.json")).read_text(encoding="utf-8"))
    assert doc["meta"]["kind"] == "live" and [c["name"] for c in doc["configs"]] == ["t"] and doc["configs"][0]["thinking"] is True


# ---------------------------------------------------------------------------------------------- friend labels, seed, sensitive chats
def with_old_history(src: Path, friend: str, lines: int) -> None:
    con = sqlite3.connect(src / "connor.sqlite3")
    for k in range(lines):
        con.execute("INSERT INTO persona_messages(channel_id, friend, author, text, ts, msg_id, source) VALUES(?,?,?,?,?,?,?)",
                    (f"ch_{friend}", friend, "me", f"old line {k}", NOW - 400 * DAY + k, f"old{k}", "jsonl"))
    con.commit()
    con.close()


def friends_of_cases(path: Path) -> set[str]:
    """Which real friend each case of a dataset file is (from the token in the reply: the fixture's own bookkeeping)."""
    _, cases = D.read_dataset(path)
    return {friend_of((int(re.search(r"tk(\d+)x", c["reference"][0]).group(1)) - 1) // 2) for c in cases}


def test_friend_label_picks_friends_and_the_labels_do_not_move_with_the_window(tmp_path):
    for big, small in ((SAM, ALEX), (ALEX, SAM)):                     # whichever friend has the longest history is F1, whatever the window says
        root = tmp_path / big
        src = build_source(root)
        with_old_history(src, big, 40)
        for days in ("30", "60"):
            code, out, plan_doc = dry(src, root / days, "--friend-label", "F1", "--holdout-days", days, "--n", "60")
            assert code == 0 and set(plan_doc["per_friend"]) == {"F1"}
            assert friends_of_cases(next((root / days / "out").glob("dataset-*.jsonl"))) == {big}
        code, out, plan_doc = dry(src, root / "f2", "--friend-label", "f2", "--n", "60")
        assert set(plan_doc["per_friend"]) == {"F2"} and friends_of_cases(next((root / "f2" / "out").glob("dataset-*.jsonl"))) == {small}
    code, out, plan_doc = dry(src, tmp_path / "both", "--friend-label", "F1, F2", "--n", "60")
    assert set(plan_doc["per_friend"]) == {"F1", "F2"}
    lines: list[str] = []
    assert cli.main(argv(src, tmp_path / "bad", "--friend-label", "F1,F9"), say=lines.append) == 2
    assert any("no friend is labelled F9" in x for x in lines) and not (tmp_path / "bad" / "out").exists()
    assert cli.main(argv(src, tmp_path / "chara", "--character", "x", "--friend-label", "F1"), say=lines.append) == 2


def test_min_per_friend_drops_a_friend_with_too_few_cases(tmp_path):
    src = build_source(tmp_path)
    code, out, plan_doc = dry(src, tmp_path / "a", "--min-per-friend", "1000")
    assert code == 1 and "fewer than 4 cases" in out and "friend with too few cases" in out


def test_the_same_seed_gives_the_same_cases_and_another_seed_other_ones(tmp_path):
    src = build_source(tmp_path)

    def ids(tag: str, seed: str) -> list[str]:
        dry(src, tmp_path / tag, "--seed", seed, "--n", "10")
        return [c["id"] for c in D.read_dataset(next((tmp_path / tag / "out").glob("dataset-*.jsonl")))[1]]
    a, b, c = ids("a", "1"), ids("b", "1"), ids("c", "2")
    assert len(a) == 10 and a == b and set(a) != set(c)


def test_sensitive_chats_are_skipped_unless_kept(tmp_path):
    src = build_source(tmp_path)

    def truths(tag: str, *extra: str) -> tuple[str, str]:
        _, out, _ = dry(src, tmp_path / tag, "--n", "90", *extra)
        _, cases = D.read_dataset(next((tmp_path / tag / "out").glob("dataset-*.jsonl")))
        return out, " ".join(" ".join(c["reference"]) for c in cases)
    out, text = truths("a")
    assert tk(2 * SENSITIVE + 1) not in text and "private topic 1" in out
    out, text = truths("b", "--keep-sensitive")
    assert tk(2 * SENSITIVE + 1) in text and "private topic" not in out


# ---------------------------------------------------------------------------------------------- the real run, judge included
class Recorder:
    """A stand-in client for reply and judge: the judge always answers `pick`; replies are a fixed line."""

    def __init__(self, pick: str = "A"):
        self.pick, self.n, self.judged = pick, 0, 0
        self.messages = self

    async def create(self, **kw):
        self.n += 1
        if kw.get("system") == H.JUDGE_SYSTEM:
            self.judged += 1
            text = json.dumps({"real": self.pick, "confidence": 0.9, "reason": "x"})
        else:
            text = fakes.reply_json(["yeah sure"])
        return NS(content=[NS(type="text", text=text)], usage=NS(input_tokens=100, output_tokens=20), stop_reason="end_turn")


def test_the_judge_is_scored_against_the_shuffled_order_and_costed_in_the_estimate(tmp_path):
    src = build_source(tmp_path)
    stub, lines = Recorder("A"), []                    # always says A: right only when A was the real one
    code = cli.main(argv(src, tmp_path, "--run", "--max-usd", "5", "--judge", "--configs", "a,d"), client_factory=lambda m: stub, say=lines.append)
    assert code == 0
    assert any(x.startswith("judge") and "$" in x for x in lines) and any(x.startswith("ALL") for x in lines)
    doc = json.loads(next((tmp_path / "out").glob("results-*-live.json")).read_text(encoding="utf-8"))
    js = [r["judge"] for r in doc["rows"]]
    assert len(js) == 40 and stub.judged == 40 and {j["real_is"] for j in js} == {"A", "B"}     # the order really was shuffled
    assert all(j["correct"] == (j["real_is"] == "A") and j["picked"] == "A" for j in js)
    for name in ("a_full", "d_bare"):
        mine = [r["judge"] for r in doc["rows"] if r["config"] == name]
        assert doc["judge"][name]["accuracy"] == pytest.approx(sum(j["real_is"] == "A" for j in mine) / len(mine))
        assert doc["judge"][name]["ci95"][0] < doc["judge"][name]["accuracy"] < doc["judge"][name]["ci95"][1]


# ---------------------------------------------------------------------------------------------- leak detector, unit level
def test_a_repeated_stock_line_is_explained_but_a_leak_is_not_and_like_wildcards_are_escaped():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE persona_messages(text TEXT, ts REAL)")
    case = D.Case(id="c", label="F1", ts=100.0, reference=["x"], incoming=["y"], friend_key="f")

    def check(rows, lines, earlier=()):
        db.execute("DELETE FROM persona_messages")
        db.executemany("INSERT INTO persona_messages VALUES(?,?)", rows)
        data = NS(cutoff=100.0, chats=NS(rows={"f": [{"author": "me", "text": t, "ts": ts} for t, ts in earlier]}))
        return H.leaks(db, [{"kind": "reply", "case": "c", "leak_lines": lines}, {"kind": "reply", "case": "c", "leak_lines": []}],
                       {"c": case}, data)
    stock = ["see you at the usual place"]
    assert check([("See you at the usual place!", 50.0)], stock) == (1, 0)                # said before the cut: fine
    assert check([("See you at the usual place!", 150.0)], stock) == (1, 1)               # only after it: a leak
    assert check([], stock, earlier=[("See you at the usual place", 10.0)]) == (1, 0)     # said earlier in this chat: fine
    assert check([], stock, earlier=[("See you at the usual place", 120.0)]) == (1, 1)    # ...but not later in it
    for line, said, other in (("100% sure, see you", "100% sure, see you", "100x sure, see you"),         # % is not a wildcard
                              ("ok_so, see you", "ok_so, see you", "okXso, see you"),                    # nor is _
                              ("no!way, see you", "no!way, see you", "nowhere, see you")):              # and the escape character is escaped
        assert check([(said, 10.0)], [line]) == (1, 0)
        assert check([(other, 10.0)], [line]) == (1, 1)
