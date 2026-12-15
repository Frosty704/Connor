"""Command line of the persona benchmark. See run.py for what it does and how to run it."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import random
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "core") not in sys.path:
    sys.path.insert(0, str(ROOT / "core"))
os.environ.setdefault("CONNOR_NO_BG_INDEX", "1")

from . import calibration              # noqa: E402
from . import configs as cfgs          # noqa: E402
from . import dataset as ds_mod        # noqa: E402
from . import fakes, harness as H, scoring   # noqa: E402
from . import gap as gapmod                   # noqa: E402
from . import vocab                           # noqa: E402

DEFAULT_OUT = ROOT / "data" / "research" / "persona-quality"
JUDGE_MODEL = "claude-sonnet-5-5"
PRIVATE_LABELS = {"grief", "health", "crisis", "mental health", "relationship", "money", "personal info", "legal", "conflict"}
FAKE_CYCLE = ("owner_like", "bland", "shouty", "repeating")
MAX_REPEAT = 50
CAVEATS = [
    "profile.md, the card, style_stats and the per-friend notes were built from the whole history before this run, so the "
    "held-out period is not held out of them; cases whose truth they quote word for word were skipped, the rest can't be undone "
    "without rebuilding them",
    "one real reply per case is a noisy target: read differences against the confidence intervals and the ceiling row",
    "older-moments search sees only history from before the cut in this run; live Connor would also find newer moments",
    "the feature gap's noise is the owner's own sampling noise at this sample size (bootstrap of the owner's real replies from the "
    "--calib-days window before the cut, 60 days by default; the report's drift table shows how far the older history differs); "
    "a generated reply set is also noisy through the model's own sampling, which only --repeat measures",
]


def parse_args(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="persona_bench", description="Offline persona benchmark: held-out real messages, Echo-style stylometry.")
    ap.add_argument("--n", type=int, default=60, help="held-out cases (default 60)")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--holdout-days", type=float, default=30, help="the most recent N days are held out (default 30)")
    ap.add_argument("--cutoff", help="hold out everything from this date on (YYYY-MM-DD, local time); beats --holdout-days")
    ap.add_argument("--configs", help="built-in configurations to compare, comma separated (default a,b,c,d when no variant is given)")
    ap.add_argument("--variant", action="append", default=[], metavar="K=V,...",
                    help="one more configuration, e.g. 'name=think,detail=full,thinking=1,effort=medium' (repeatable; keys in configs.py)")
    ap.add_argument("--variants-file", "--configs-file", dest="variants_file", metavar="FILE",
                    help="JSON list of configurations, or a bare name from persona_bench/variants/ (regression, basic)")
    ap.add_argument("--friend-label", default="", metavar="F1,F3", help="only these friends (labels are by the owner's message count, over all history)")
    ap.add_argument("--min-per-friend", type=int, default=1, help="a friend with fewer cases than this is dropped (default 1)")
    ap.add_argument("--character", metavar="PROFILE", help="score a character profile against its own held-out saved lines instead")
    ap.add_argument("--mode", choices=("auto", "draft"), default="auto", help="reply as an auto-reply friend (default) or a draft friend")
    ap.add_argument("--dataset", help="reuse the cases of a stored dataset file (its cutoff too)")
    ap.add_argument("--run", "--live", dest="run", action="store_true",
                    help="REAL model calls, after printing the estimate; needs the estimate under --max-usd (--live is the same flag)")
    ap.add_argument("--repeat", type=int, default=1, metavar="K",
                    help="run every configuration K times on the same cases with different seeds, to measure the run-to-run spread of the "
                         "feature gap (default 1; the estimate and --max-usd count all K runs)")
    ap.add_argument("--max-usd", type=float, default=1.0, help="with --run: refuse above this estimate and stop at this spend (default 1.00)")
    ap.add_argument("--fake", action="store_true", help="score stand-in replies written in code: shows the pipeline and the report, no model")
    ap.add_argument("--judge", action="store_true", help="also ask a model which of the real and a generated reply is real (OFF by default)")
    ap.add_argument("--judge-model", default=JUDGE_MODEL)
    ap.add_argument("--judge-provider", default="")
    ap.add_argument("--keep-sensitive", action="store_true", help="don't skip chats the persona's safety classifier flags (grief, health, money...)")
    ap.add_argument("--data", default=str(ROOT / "data"), help="the data folder to copy, read only (default data\\)")
    ap.add_argument("--out-dir", default=str(DEFAULT_OUT))
    ap.add_argument("--work-dir", help="where the temporary copy goes (default: a folder under --out-dir, removed at the end)")
    ap.add_argument("--keep-work", action="store_true", help="keep the temporary copy (it holds the owner's messages)")
    ap.add_argument("--pool-rows", type=int, default=150_000, help="messages before the cut read for the yardstick pool")
    ap.add_argument("--calib-days", type=float, default=ds_mod.CALIB_DAYS, metavar="N",
                    help="the owner's real replies from the N days just before the cut are the calibration block's rates and the "
                         f"feature gap's bootstrap noise (default {ds_mod.CALIB_DAYS}); 0 = every reply before the cut, as an all-time pool. "
                         "Only pre-cut replies, never a held-out one. Widened with a warning when too few are in it (--calib-min)")
    ap.add_argument("--calib-min", type=int, default=ds_mod.CALIB_MIN_REPLIES, metavar="N",
                    help=f"fewer replies than this in the --calib-days window and it is widened (default {ds_mod.CALIB_MIN_REPLIES})")
    ap.add_argument("--avoid-max-pct", type=float, default=vocab.MAX_OWNER_RATE * 100, metavar="P",
                    help="the avoid_words variants list the casual words the owner says in under P%% of their recent pre-cut messages "
                         f"(default {vocab.MAX_OWNER_RATE * 100:g}; see vocab.py)")
    ap.add_argument("--reps", type=int, default=200, help="bootstrap repetitions")
    ap.add_argument("--elo-rounds", type=int, default=300)
    ap.add_argument("--now", type=float, help=argparse.SUPPRESS)
    return ap.parse_args(argv)


def quiet_logs() -> None:
    lg = logging.getLogger("connor")
    lg.handlers = [logging.NullHandler()]
    lg.propagate = False


def median(xs: list[int]) -> int:
    return int(statistics.median(xs)) if xs else 0


def pick_configs(args: argparse.Namespace) -> list[cfgs.Config]:
    """--configs (built-ins), --variants-file and --variant, in that order; with none of them the four built-ins (or, with
    --character, the character's own three)."""
    out: list[cfgs.Config] = []
    if args.configs:
        if args.character:
            raise ValueError("--configs names the built-ins, which score the owner's profile: with --character use --variant")
        out += cfgs.builtin([x.strip() for x in args.configs.split(",") if x.strip()])
    if args.variants_file:
        out += cfgs.load_file(args.variants_file)
    out += [cfgs.from_dict(cfgs.parse_spec(spec), len(out) + i) for i, spec in enumerate(args.variant, 1)]
    if not out and args.character:
        pid = args.character
        out = [cfgs.from_dict({"name": f"{pid}_full", "profile": pid, "detail": "full", "examples": 8, "anchors": 3}),
               cfgs.from_dict({"name": f"{pid}_card", "profile": pid, "detail": "card", "examples": 0, "anchors": 0}),
               cfgs.from_dict({"name": f"{pid}_no_examples", "profile": pid, "detail": "full", "examples": 0, "anchors": 0})]
    elif not out:
        out = cfgs.builtin(None)
    return cfgs.ensure_unique(out)


def topic_check(keep: bool) -> Callable[[str], bool] | None:
    """The persona's own classifier for chats about grief, health, money... (skipped by default: the paid run sends the
    chat to a model provider, as live Connor does, but a benchmark has no need to)."""
    if keep:
        return None
    from connor.modules.discord.persona import generate as G
    check, out = getattr(G, "check_incoming", None), getattr(G, "raises_safety", None)

    def fn(text: str) -> bool:
        if check is not None and set(check(text, unfiltered=False)) & PRIVATE_LABELS:
            return True
        return bool(out is not None and out([text]))
    return fn


def cutoff_of(args: argparse.Namespace, header: dict | None) -> float:
    if header:
        return float(header["cutoff"])
    if args.cutoff:
        return datetime.strptime(args.cutoff, "%Y-%m-%d").timestamp()
    return (args.now or time.time()) - args.holdout_days * 86400


def fmt_usd(x: float) -> str:
    return f"${x:.3f}" if x < 1 else f"${x:.2f}"


def print_estimate(say: Callable[[str], None], configs: list[cfgs.Config], eff: list[dict], records: list[dict], pricing: H.Pricing,
                   judge: bool, repeat: int = 1) -> tuple[H.Estimate, dict]:
    say("")
    say("estimate (no model call was made; tokens = characters / 4, there is no local tokenizer and the provider's counter is a network call)")
    if repeat > 1:
        say(f"--repeat {repeat}: every configuration runs {repeat} times on the same cases; calls and $ below are for all {repeat} runs")
    w = max(18, max((len(c.name) for c in configs), default=0) + 2)
    say(f"{'configuration':<{w}}{'model':<28}{'calls':>6}{'prompt tok/call':>17}{'cached':>8}{'out':>6}{'upper $':>10}{'cache-hit $':>13}{'chars/3 $':>11}")
    per: dict[str, H.Estimate] = {}
    regen_extra: H.Estimate | None = None
    for c, e in zip(configs, eff):
        recs = [r for r in records if r["config"] == c.name and r["kind"] == "reply"]
        base_est = H.estimate(recs, pricing)
        est = H.scaled(base_est, 1 + vocab.ASSUMED_REGEN_RATE) if "avoid_words_check" in c.patches else base_est
        extra = H.minus(est, base_est)
        regen_extra = extra if regen_extra is None else H.plus(regen_extra, extra)
        per[c.name] = est
        say(f"{c.name:<{w}}{e['model'][:27]:<28}{est.calls:>6}{median([r['cached'] + r['fresh'] for r in recs]):>17}"
            f"{median([r['cached'] for r in recs]):>8}{median([r['out'] for r in recs]):>6}{fmt_usd(est.usd):>10}"
            f"{fmt_usd(est.usd_cached):>13}{fmt_usd(est.usd_high):>11}")
    total = H.estimate([r for r in records if r["kind"] == "reply"], pricing)
    if regen_extra is not None:
        total = H.plus(total, regen_extra)
    say(f"{'replies total':<{w}}{'':<28}{total.calls:>6}{'':>17}{'':>8}{'':>6}{fmt_usd(total.usd):>10}{fmt_usd(total.usd_cached):>13}{fmt_usd(total.usd_high):>11}")
    grand = total
    if judge:
        j = H.estimate(records, pricing, kinds=("judge",))
        say(f"{'judge':<{w}}{'':<28}{j.calls:>6}{'':>17}{'':>8}{'':>6}{fmt_usd(j.usd):>10}{fmt_usd(j.usd_cached):>13}{fmt_usd(j.usd_high):>11}")
        grand = H.Estimate(calls=total.calls + j.calls, usd=total.usd + j.usd, usd_cached=total.usd_cached + j.usd_cached,
                           usd_high=total.usd_high + j.usd_high, unpriced=total.unpriced | j.unpriced)
        say(f"{'ALL':<{w}}{'':<28}{grand.calls:>6}{'':>17}{'':>8}{'':>6}{fmt_usd(grand.usd):>10}{fmt_usd(grand.usd_cached):>13}{fmt_usd(grand.usd_high):>11}")
    say(f"upper $ = every cached part billed as a cache write, nothing read from the cache, +{round((H.RETRY_MARGIN - 1) * 100)}% for retries; "
        "cache-hit $ = one write per distinct cached prompt and reads after (only if the prompt is long enough to be cached); "
        "chars/3 $ = the upper bound if the text is token-dense (emoji, names).")
    if any("avoid_words_check" in c.patches for c in configs):
        say(f"{', '.join(c.name for c in configs if 'avoid_words_check' in c.patches)}: calls and $ include an ASSUMED {vocab.ASSUMED_REGEN_RATE:.0%} of "
            f"replies being regenerated once (a guess: the dry run's stand-in never says a listed word, so no regeneration happens here; "
            f"the real rate is counted in the report). A regeneration is billed like the first call (the note it adds is a few tokens).")
    if grand.unpriced:
        say(f"NO LIST PRICE for {', '.join(sorted(grand.unpriced))}: cost shown as 0 for it")
    return grand, per


def results_json(args: argparse.Namespace, data: ds_mod.Dataset, configs: list[cfgs.Config], eff: list[dict], rows: list[H.Row],
                 res: dict, judge: dict | None, meta: dict) -> dict:
    return {"meta": meta, "configs": eff, "cases": [c.public() for c in data.cases],
            "rows": [r.__dict__ for r in rows], "scores": res, "judge": judge}


def outputs_of(data: ds_mod.Dataset, configs: list[cfgs.Config], rows: list[H.Row]) -> dict[str, list[list[str]]]:
    by = {(r.config, r.case): r for r in rows}
    return {c.name: [list(by[(c.name, case.id)].messages) if (c.name, case.id) in by and not by[(c.name, case.id)].error else []
                     for case in data.cases] for c in configs}


def write_outputs(out: Path, stamp: str, kind: str, doc: dict, md: str) -> tuple[Path, Path]:
    out.mkdir(parents=True, exist_ok=True)
    j, m = out / f"results-{stamp}-{kind}.json", out / f"report-{stamp}-{kind}.md"
    j.write_text(json.dumps(doc, indent=1, ensure_ascii=False), encoding="utf-8")
    m.write_text(md, encoding="utf-8")
    return j, m


async def run(args: argparse.Namespace, say: Callable[[str], None], client_factory: Callable | None = None) -> int:
    t0 = time.time()
    quiet_logs()
    if args.run and args.fake:
        say("--run and --fake can't be combined")
        return 2
    if args.character and args.friend_label.strip():
        say("--friend-label picks friends of the owner's chats; a --character run has none")
        return 2
    if not 1 <= args.repeat <= MAX_REPEAT:
        say(f"--repeat must be 1 to {MAX_REPEAT}")
        return 2
    if args.calib_days < 0 or args.calib_min < 1:
        say("--calib-days must be 0 (every reply before the cut) or more, and --calib-min at least 1")
        return 2
    try:
        configs = pick_configs(args)
    except (ValueError, OSError, KeyError) as e:
        say(f"configurations: {e}")
        return 2
    missing = cfgs.check_patch_targets()
    if missing:
        say("the persona code changed under this harness; patch target(s) gone: " + "; ".join(missing))
        return 2
    out = Path(args.out_dir)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    header, only_ids = None, None
    if args.dataset:
        header, cases = ds_mod.read_dataset(Path(args.dataset))
        only_ids = {c["id"] for c in cases}
    work = Path(args.work_dir) if args.work_dir else out / "work" / f"{stamp}-{os.getpid()}"
    src = Path(args.data)
    sb = H.Sandbox(src, work, keep=args.keep_work)
    character = bool(args.character)
    try:
        # ------------------------------------------------------------------ the copy and the dataset
        if character:
            sb.build(empty_db=True)
            pid = args.character
            ex_path = sb.data / "persona" / "profiles" / pid / "examples.jsonl"
            if not ex_path.is_file():
                say(f"profile {pid!r} has no examples.jsonl at {ex_path.parent.name}: nothing to hold out")
                return 1
            rows_in = [json.loads(x) for x in ex_path.read_text(encoding="utf-8").splitlines() if x.strip()]
            cases, pool, kept = ds_mod.character_dataset(rows_in, args.n, args.seed)
            ex_path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in kept), encoding="utf-8")
            data = ds_mod.Dataset(cases=cases, pool=pool, chats=ds_mod.Chats([]), cutoff=0.0, seed=args.seed, kind="character",
                                  per_friend={"C1": len(cases)}, friends=1, candidates=len(rows_in))
            cut_note = f"character {pid}: {len(cases)} of its {len(rows_in)} saved lines held out and removed from the profile's examples"
            say(f"dataset: {cut_note}; {len(pool)} remaining lines as the style pool")
        else:
            say("copying the database (read only source)...")
            sb.build()
            prefixes = friend_prefixes_for(sb)
            conn = sb.conn()
            try:
                marked_new = ds_mod.mark_connor(conn, prefixes)
                cutoff = cutoff_of(args, header)
                quote = H.profile_text(sb.data / "persona", sorted({"me"} | {c.surface.get("profile") for c in configs
                                                                             if c.surface.get("profile") and c.surface.get("profile") != "connor"}))
                want = {x.strip().upper() for x in args.friend_label.split(",") if x.strip()}
                data = ds_mod.build_dataset(conn, cutoff=cutoff, n=args.n, seed=args.seed, prefixes=prefixes,
                                            topic_check=topic_check(args.keep_sensitive), quote_text=quote, only_ids=only_ids,
                                            friend_labels_from=ds_mod.owner_counts(conn), pool_rows=args.pool_rows,
                                            min_per_friend=args.min_per_friend, only_labels=want or None)
            finally:
                conn.close()
            unknown = sorted(want - set(data.labels.values()))
            if unknown:
                say(f"--friend-label: no friend is labelled {', '.join(unknown)} (the labels run F1 to F{len(data.labels)})")
                return 2
            removed = sb.cut(data.cutoff)
            day = datetime.fromtimestamp(data.cutoff).strftime("%Y-%m-%d %H:%M")
            say(f"held out: everything from {day} on ({removed} stored messages removed from the copy)")
            say(f"owner-reply candidates in the window: {data.candidates}; chosen {len(data.cases)} "
                f"({', '.join(f'{k}: {v}' for k, v in sorted(data.per_friend.items())) or 'none'}); {data.friends} friends have messages in the window")
            say(f"Connor-sent lines excluded: {data.connor_marked} stored lines marked in the copy ({marked_new} by this harness's matcher); "
                f"replies dropped whole for containing one: {data.skipped.get('sent by Connor', 0)}")
            say("other skips: " + (", ".join(f"{k} {v}" for k, v in data.skipped.most_common() if k != "sent by Connor") or "nothing"))
            say(f"real replies before the cut for the yardstick and ceiling: {len(data.pool)}")
        win = ds_mod.recent_window(data.pool, data.pool_ts, data.cutoff, args.calib_days, args.calib_min)
        data.window = win                              # only replies from before the cut (recent_window never looks past it)
        say(f"recent window (--calib-days {args.calib_days:g}, --calib-min {args.calib_min}): {win.describe()}; "
            "it sets the calibration block's rates and the feature gap's noise")
        if win.warning:
            say(f"WARNING: {win.warning}")
        if len(data.cases) < 4:
            say("fewer than 4 cases: nothing to benchmark")
            return 1
        out.mkdir(parents=True, exist_ok=True)
        ds_path = out / (f"dataset-{datetime.fromtimestamp(data.cutoff).strftime('%Y%m%d')}-seed{args.seed}-n{len(data.cases)}.jsonl"
                         if not character else f"dataset-character-{args.character}-seed{args.seed}-n{len(data.cases)}.jsonl")
        if args.dataset:
            ds_path = Path(args.dataset)         # reused, not written: the dry run's record names the file the cases really came from
        else:
            ds_mod.write_dataset(ds_path, data)

        # ------------------------------------------------------------------ the calibration block (the owner's pre-cut rates)
        calib_doc = None
        cfgs.set_calibration("")
        asking = [c.name for c in configs if "calibration" in c.patches]
        if asking:
            rt = calibration.rates(win.replies)           # the recent window: only replies from before the cut, no held-out number gets in
            tpl = calibration.render(rt)
            cfgs.set_calibration(tpl)
            calib_doc = {"for": asking, "from_replies": rt["replies"], "from_messages": rt["messages"], "tokens_est": H.est_tokens(tpl),
                         "window": win.info(), "rates": {k: round(v, 4) for k, v in rt.items()}, "block": tpl}
            say("")
            say(f"calibration block, appended to the end of the system prompt of {', '.join(asking)} (the owner's rates over {rt['replies']} "
                f"real replies, {'the whole history before the cut' if win.days is None else f'the last {win.days:g} days before the cut'}; "
                f"~{calib_doc['tokens_est']} tokens; the owner's name replaces {{me}}):")
            for line in tpl.splitlines():
                say("  | " + line)
        # ------------------------------------------------------------------ the avoid list (the owner's pre-cut vocabulary)
        avoid_doc = None
        cfgs.set_avoid_words(())
        asking_av = [c.name for c in configs if {"avoid_words", "avoid_words_check"} & set(c.patches)]
        if asking_av:
            top = args.avoid_max_pct / 100
            avoid = vocab.owner_avoid_words(win.replies, max_rate=top)
            own_rates, own_n = vocab.message_rates(win.replies)
            if not avoid:
                say(f"the avoid list is empty ({own_n} owner messages in the recent window; at least {vocab.MIN_MESSAGES} are needed, "
                    f"and a word is listed only when the owner says it in under {top:.1%} of messages): "
                    f"{', '.join(asking_av)} would be a copy of another configuration. Stopping.")
                return 2
            cfgs.set_avoid_words(avoid)
            avoid_doc = {"for": asking_av, "words": avoid, "from_messages": own_n, "from_replies": len(win.replies),
                         "max_owner_rate": top, "order": "vocab.GENERIC_FIRST",
                         "owner_rates": {w: round(own_rates.get(w, 0.0), 4) for w in avoid},
                         "assumed_regen_rate": vocab.ASSUMED_REGEN_RATE, "line": vocab.line(avoid)}
            say("")
            say(f"avoid list ({len(avoid)} casual words the owner says in under {top:.1%} of their {own_n} recent pre-cut messages; "
                f"most generic first), for {', '.join(asking_av)}:")
            say("  " + ", ".join(avoid))
        drift = gapmod.drift(data.pool, win.replies, data.truth())
        say("")
        say(f"drift, chat features over the all-time pool ({len(data.pool)} replies), the recent window ({len(win.replies)}) and the real "
            f"held-out replies ({len(data.cases)} cases); this table is in the report too:")
        say(f"  {'feature':<24}{'all-time':>10}{'window':>10}{'held-out':>10}")
        for key, v in drift.items():
            say(f"  {key:<24}{v['all_time']:>10.3f}{v['window']:>10.3f}{v['held_out']:>10.3f}")

        # ------------------------------------------------------------------ the plan pass: every prompt, no model
        with sb.use():
            from connor.modules.discord.persona import search, store
            store.ensure_schema()
            search.ensure_index(False)
            svc, core = await H.make_service(sb.data / "settings.json")
            base = H.baseline_patch(svc)
            eff = []
            for c in configs:
                H.apply_config(svc, base, c)
                eff.append(H.effective(svc, c, args.mode))
            if not character:
                idx = await asyncio.to_thread(svc._index_sync)
                newest = max((p.ts for p in idx.pairs), default=0.0)
                say(f"example index: {len(idx)} pairs, newest {datetime.fromtimestamp(newest).strftime('%Y-%m-%d')} "
                    f"(cut {datetime.fromtimestamp(data.cutoff).strftime('%Y-%m-%d')})")
                if newest >= data.cutoff:
                    say("HELD-OUT LEAK: the example index holds a line from the held-out period. Stopping.")
                    return 4
            for e in eff:
                say(f"config {e['name']}: profile {e['profile']}, detail {e['detail']}, examples {e['examples']}, anchors {e['anchors']}, "
                    f"{e['model']}, effort {e['effort']}, thinking {e['thinking']}, safety {e['safety']}, {e['mode']}"
                    + (f", patches {','.join(e['patches'])}" if e["patches"] else ""))
            pricing = H.Pricing()
            records: list[dict] = []
            judge_model = None
            plan_judge = None
            if args.judge:
                from connor import llm
                judge_model = llm.ref(args.judge_provider, args.judge_model)
                plan_judge = H.JudgeRun(H.Probe(H.Canned(H.CANNED_JUDGE), records, "judge"), judge_model, data.pool, args.seed)

            def planner(c, case):
                return H.Probe(H.Canned(H.CANNED_REPLY_CLEAN if "avoid_words_check" in c.patches else H.CANNED_REPLY), records, "reply")
            ran = 0
            with H.no_network():
                for rep in range(args.repeat):             # every run's prompts: another seed picks other retrieved examples
                    plan = await H.replay(svc, data, configs, planner, base=base, mode=args.mode, seed=H.run_seed(args.seed, rep),
                                          character=character, judge=plan_judge,
                                          progress=(lambda i, n: say(f"  planned {i}/{n} cases") if i % 20 == 0 and rep == 0 else None))
                    ran += sum(1 for r in plan if r.ran)
            say(f"plan: {ran} of {len(data.cases) * len(configs) * args.repeat} case x configuration prompts built"
                + (f" ({args.repeat} runs)" if args.repeat > 1 else ""))
            grand, per = print_estimate(say, configs, eff, records, pricing, args.judge, args.repeat)
            sconn = sb.conn()
            try:
                total, bad = H.leaks(sconn, records, {c.id: c for c in data.cases}, data) if not character else (0, 0)
            finally:
                sconn.close()
            say(f"prompts holding a held-out reply line word for word: {total}; not explained by the owner having said it before the "
                f"case: {bad} (must be 0)")
            if bad:
                say("LEAK: the held-out reply, or something after it, reached a prompt. Don't trust a run until this is 0.")
                return 4
            regen_names = {c.name for c in configs if "avoid_words_check" in c.patches}
            plan_doc = {"created": stamp, "cases": len(data.cases), "repeat": args.repeat, "per_friend": data.per_friend,
                        "skipped": dict(data.skipped),
                        "connor_lines_marked": data.connor_marked, "pool": len(data.pool), "configs": eff,
                        "estimate": {n: {"calls": e.calls, "usd_upper": round(e.usd, 4), "usd_if_cache_hits": round(e.usd_cached, 4),
                                         "usd_chars_over_3": round(e.usd_high, 4),
                                         **({"assumed_regen_rate": vocab.ASSUMED_REGEN_RATE} if n in regen_names else {})}
                                     for n, e in per.items()},
                        "total_usd_upper": round(grand.usd, 4), "total_usd_if_cache_hits": round(grand.usd_cached, 4),
                        "total_usd_upper_per_run": round(grand.usd / args.repeat, 4),
                        "calibration": calib_doc, "avoid_words": avoid_doc, "recent_window": win.info(), "drift": drift,
                        "prompts_with_held_out_line": total, "unexplained": bad, "dataset": ds_path.name}
            (out / f"dryrun-{stamp}.json").write_text(json.dumps(plan_doc, indent=1), encoding="utf-8")
            say((f"reused {ds_path.name}; wrote dryrun-{stamp}.json" if args.dataset else f"wrote {ds_path.name} and dryrun-{stamp}.json") + f" in {out}")

            meta = {"created": datetime.now().strftime("%Y-%m-%d %H:%M"), "seed": args.seed, "friends": len(data.per_friend),
                    "holdout": (f"from {datetime.fromtimestamp(data.cutoff).strftime('%Y-%m-%d')}" if not character
                                else f"character lines held out ({len(data.cases)})"), "notes": CAVEATS + ([win.warning] if win.warning else []),
                    "calib_window": win.info(), "calibration": bool(asking),
                    "avoid": ({k: avoid_doc[k] for k in ("for", "words", "from_messages", "max_owner_rate")} if avoid_doc else None)}

            # ------------------------------------------------------------------ fake pass
            if args.fake:
                say("")
                say("FAKE run: stand-in replies written in code, no model, no cost")
                styles = {c.name: FAKE_CYCLE[i % len(FAKE_CYCLE)] for i, c in enumerate(configs)}
                say("stand-ins: " + ", ".join(f"{k}={v}" for k, v in styles.items()))
                fj = fakes.FakeJudge(args.seed) if args.judge else None
                jr = H.JudgeRun(H.Probe(fj, records[:0], "judge"), judge_model, data.pool, args.seed) if fj else None
                sink: list[dict] = []
                rows: list[H.Row] = []
                for rep in range(args.repeat):
                    rs = H.run_seed(args.seed, rep)
                    with H.no_network():
                        got = await H.replay(svc, data, configs, lambda c, case: H.Probe(fakes.style_client(styles[c.name], case, data.pool, rs), sink),
                                             base=base, mode=args.mode, seed=rs, character=character, judge=jr)
                    for r in got:
                        r.run = rep
                    rows += got
                return finish(args, say, out, stamp, "fake", data, configs, eff, rows, meta | {"fake": True, "kind": "fake"}, t0)

            # ------------------------------------------------------------------ the real run
            why = H.refusal(args.run, args.max_usd, grand)
            if not args.run:
                say("")
                say("DRY RUN: no model call was made. A real run needs --run (and --max-usd above the 'upper $' total).")
                return 0
            if why:
                say(f"REFUSED: {why}")
                return 2
            say("")
            say(f"REAL RUN: sending requests now (estimate upper ${grand.usd:.2f}, cap ${args.max_usd:.2f})")
            spend, sink, clients = H.Spend(), [], {}
            factory = client_factory or H.real_client

            def client_for_model(model):
                k = f"{getattr(model, 'provider', '')}:{model}"
                if k not in clients:
                    clients[k] = H.Metered(factory(model), args.max_usd, spend)
                return clients[k]

            jr = H.JudgeRun(H.Probe(client_for_model(judge_model), sink, "judge"), judge_model, data.pool, args.seed) if args.judge else None
            rows = []
            for rep in range(args.repeat):
                if spend.exceeded:
                    break
                tag = f"run {rep + 1}/{args.repeat}, " if args.repeat > 1 else ""
                got = await H.replay(svc, data, configs, lambda c, case: H.Probe(client_for_model(svc.reply_model()), sink, "reply"),
                                     base=base, mode=args.mode, seed=H.run_seed(args.seed, rep), character=character, judge=jr,
                                     stop=lambda: spend.exceeded,
                                     progress=lambda i, n: say(f"  {tag}{i}/{n} cases, ${spend.usd:.3f}") if i % 10 == 0 else None)
                for r in got:
                    r.run = rep
                rows += got
            meta |= {"kind": "live", "spent_usd": spend.usd, "max_usd": args.max_usd, "estimated_usd": grand.usd, "calls": spend.calls,
                     "tokens_in": spend.input, "tokens_out": spend.output, "stopped_at_cap": spend.exceeded}
            say(f"spent ${spend.usd:.3f} of ${args.max_usd:.2f} in {spend.calls} calls (estimate was upper ${grand.usd:.2f})")
            code = finish(args, say, out, stamp, "live", data, configs, eff, rows, meta, t0)
            if spend.exceeded:
                say("STOPPED at the spend cap: the results are partial")
                return 3
            return code
    finally:
        cfgs.set_calibration("")
        cfgs.set_avoid_words(())
        sb.close()
        if not args.work_dir:
            with contextlib.suppress(OSError):
                (out / "work").rmdir()                  # only if nothing else is in it


def friend_prefixes_for(sb: H.Sandbox) -> dict[str, str]:
    return H.friend_prefixes(sb.data / "settings.json")


def finish(args, say, out: Path, stamp: str, kind: str, data, configs, eff, rows, meta, t0) -> int:
    by_run: dict[int, list[H.Row]] = {}
    for r in rows:
        by_run.setdefault(r.run, []).append(r)
    full = len(data.cases) * len(configs)
    use = [k for k in sorted(by_run) if len(by_run[k]) == full] or [0]          # a run the spend cap cut short isn't a run
    per_run = [outputs_of(data, configs, by_run.get(k, [])) for k in use]
    outputs = per_run[0]
    runs = {c.name: [po[c.name] for po in per_run] for c in configs}
    meta = meta | {"repeat": args.repeat, "runs_scored": len(use)}
    if meta.get("avoid"):
        meta["regenerations"] = vocab.regen_counts(rows, [c.name for c in configs if "avoid_words_check" in c.patches])
        for name, d in meta["regenerations"].items():
            say(f"{name}: {d['regenerations']} of {d['replies']} replies regenerated for an avoided word "
                f"({d['still_has_word']} still had one, {d['kept_first']} kept the first reply)")
    if len(use) < args.repeat:
        meta["notes"] = list(meta.get("notes", [])) + [f"only {len(use)} of the {args.repeat} runs finished (the spend cap): the run-to-run noise is from those"]
    res = scoring.score(data.truth(), outputs, data.pool, seed=args.seed, reps=args.reps, elo_rounds=args.elo_rounds,
                        population=data.population, runs=runs, noise_pool=data.window.replies if data.window else None)
    judge = None
    if args.judge:
        judge = {c.name: scoring.judge_summary([r.judge for r in rows if r.config == c.name and r.judge]) for c in configs}
    md = scoring.markdown(meta, res, judge)
    doc = results_json(args, data, configs, eff, rows, res, judge, meta)
    j, m = write_outputs(out, stamp, kind, doc, md)
    say("")
    w = max(18, max((len(c.name) for c in configs), default=0) + 2)
    g = res["gap"]
    say(f"feature gap (the ranking; mean over chat features of |config - real| in units of the owner's own sampling noise; lower is better; "
        f"{len(use)} run{'s' if len(use) != 1 else ''} per configuration)")
    say(f"{'configuration':<{w}}{'gap':>7}{'run sd':>8}{'runs':>6}{'over ' + format(g['flag'], '.0f'):>8}")
    for name in g["order"]:
        c = g["configs"][name]
        say(f"{name:<{w}}{c['mean']:>7.2f}{'-' if c['sd'] is None else format(c['sd'], '.2f'):>8}{c['n']:>6}{len(c['flagged']):>8}")
    say(f"{'owner resampled':<{w}}{g['reference']['mean']:>7.2f}{'':>8}{'':>6}{'':>8}  (what a perfect imitator scores)")
    if g["pooled_sd"] is None:
        say("one run per configuration: the run-to-run noise is not measured; use --repeat 2 or more before reading a difference")
    else:
        say(f"run-to-run sd of one run {g['pooled_sd']:.2f}; not distinguishable from the best: {', '.join(g['tied_with_best']) or 'none'}")
    say("")
    say("not used for ranking on short chat text (they reward average-sounding text):")
    say(f"{'configuration':<{w}}{'empty':>6}{'Delta':>8}{'distort':>9}{'surface':>9}{'mean':>8}{'Elo':>7}")
    for s in sorted(res["configs"], key=lambda s: s["mean"]):
        say(f"{s['name']:<{w}}{s['empty']:>6}{s['distances']['delta']:>8.3f}{s['distances']['distortion']:>9.3f}{s['distances']['surface']:>9.3f}"
            f"{s['mean']:>8.3f}{res['elo']['ratings'][s['name']]:>7.0f}")
    c = res["ceiling"]
    say(f"{'owner vs owner':<{w}}{'':>6}{c['delta']['mean']:>8.3f}{c['distortion']['mean']:>9.3f}{c['surface']['mean']:>9.3f}{c['mean']:>8.3f}"
        f"{res['elo']['ratings'][scoring.OWNER2]:>7.0f}  (the ceiling)")
    if kind == "fake":
        say("FAKE: these numbers come from stand-in replies and say nothing about any configuration")
    say(f"wrote {j.name} and {m.name} in {out} ({time.time() - t0:.0f}s)")
    return 0


def main(argv: list[str] | None = None, *, client_factory: Callable | None = None, say: Callable[[str], None] = print) -> int:
    args = parse_args(list(sys.argv[1:] if argv is None else argv))
    return asyncio.run(run(args, say, client_factory))
