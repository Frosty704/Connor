"""Scores a set of configurations against the owner's real held-out replies, and ranks them with a style Elo.

Inputs are plain lists, so nothing here touches Connor, a database or a model:

    truth     the owner's real replies to the held-out chats, one reply (a list of messages) per case
    outputs   {configuration name: its reply to each of those cases, same order}. A failed or empty reply is []
    pool      other real replies of the owner, from BEFORE the held-out period. Half fits the background (what noise
              looks like); the other half is the ceiling, "the owner against the owner".

Distances (stylometry.py) are between SAMPLES. Lower is closer. The three measures: Burrows's cosine Delta, text
distortion 3-grams, and the surface features in units of the owner's own sample-to-sample noise.

The RANKING is not any of these: it is the feature gap of gap.py (per chat feature, in units of the owner's own sampling
noise, with the run-to-run spread when --repeat gives one). Delta, distortion and Elo stay in the report, under a
heading that says so.

Style Elo: a match draws a random subset of the cases. The truth for those cases is the target. Two players each
put up their replies to the same cases (the owner's second sample puts up random replies from the ceiling pool), and
whichever is closer to the target on more of the three measures wins that share of the game. Ratings start at 1000.
"""
from __future__ import annotations

import itertools
import math
import random
import statistics
from dataclasses import dataclass
from typing import Sequence

from . import gap as gapmod
from . import stylometry as sty

Reply = Sequence[str]
OWNER2 = "owner (second real sample)"          # the ceiling's name in the Elo table


def pick(sample: Sequence[Reply], idx: Sequence[int]) -> list[Reply]:
    return [sample[i] for i in idx]


def percentile_ci(values: list[float], lo: float = 0.025, hi: float = 0.975) -> tuple[float, float]:
    if not values:
        return float("nan"), float("nan")
    v = sorted(values)
    return v[min(len(v) - 1, int(lo * len(v)))], v[min(len(v) - 1, max(0, int(math.ceil(hi * len(v))) - 1))]


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if not n:
        return float("nan"), float("nan")
    p = k / n
    den = 1 + z * z / n
    mid = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return max(0.0, mid - half), min(1.0, mid + half)


def split_pool(pool: Sequence[Reply], seed: int) -> tuple[list[Reply], list[Reply]]:
    """(background pool, ceiling pool): two disjoint halves, so the ceiling isn't scored against text its own
    noise yardstick was made from. Under 40 replies there's nothing to split: both are the whole pool."""
    pool = list(pool)
    if len(pool) < 40:
        return pool, pool
    rng = random.Random(f"{seed}:split")
    rng.shuffle(pool)
    return pool[: len(pool) // 2], pool[len(pool) // 2:]


@dataclass
class Scored:
    name: str
    cases: int
    empty: int
    distances: dict                 # measure -> distance to the truth
    ci: dict                        # measure -> [lo, hi] (bootstrap over cases)
    mean: float                     # unweighted mean of the three, for sorting
    mean_ci: list
    surface_diffs: dict             # feature -> |config - truth| in noise units
    features: dict                  # feature -> value in this configuration's replies
    vs_first: dict | None = None    # paired difference of `mean` to the first configuration


def score(truth: Sequence[Reply], outputs: dict[str, Sequence[Reply]], pool: Sequence[Reply], *, seed: int = 1,
          reps: int = 200, chunks: int = 200, elo_rounds: int = 300, population: Sequence[Reply] | None = None,
          runs: dict[str, list[Sequence[Reply]]] | None = None, noise_pool: Sequence[Reply] | None = None) -> dict:
    """The whole comparison. Returns a JSON-able dict: per-configuration scores, the truth's and the ceiling's
    features, the Elo table, the feature gap (`gap`), notes. `runs`: per configuration its outputs of each --repeat run
    (the first being `outputs`); the distances and Elo use `outputs` only, the feature gap uses all of them.
    `noise_pool`: the recent window of `pool` the feature gap's noise is bootstrapped from (None = all of `pool`); the
    Delta background, the ceiling and the Elo keep using the whole `pool`."""
    n = len(truth)
    if n < 4:
        raise ValueError("need at least 4 cases to score anything")
    for name, out in outputs.items():
        if len(out) != n:
            raise ValueError(f"{name}: {len(out)} replies for {n} cases")
    bg_pool, ceil_pool = split_pool(pool, seed)
    bg = sty.Background.fit(bg_pool, n, chunks, seed, population)
    rng = random.Random(f"{seed}:score")
    names = list(outputs)
    boots = [[rng.randrange(n) for _ in range(n)] for _ in range(reps)]

    scored: list[Scored] = []
    boot_means: dict[str, list[float]] = {}
    for name in names:
        out = [list(r) for r in outputs[name]]
        d = bg.distances(out, truth)
        rows = [bg.distances(pick(out, idx), pick(truth, idx)) for idx in boots]
        boot_means[name] = [sty.mean_distance(r) for r in rows]
        scored.append(Scored(
            name=name, cases=n, empty=sum(1 for r in out if not sty.messages(r)), distances=d,
            ci={m: list(percentile_ci([r[m] for r in rows])) for m in sty.MEASURES}, mean=sty.mean_distance(d),
            mean_ci=list(percentile_ci(boot_means[name])), surface_diffs=bg.surface_diffs(out, truth),
            features=sty.surface_features(out)))
    if len(scored) > 1:
        first = names[0]
        for s in scored[1:]:
            diffs = [a - b for a, b in zip(boot_means[s.name], boot_means[first])]
            s.vs_first = {"baseline": first, "mean": s.mean - scored[0].mean, "ci": list(percentile_ci(diffs)),
                          "closer_share": sum(1 for x in diffs if x < 0) / len(diffs)}

    # the ceiling: random same-size samples of the owner's real replies from before the held-out period
    ceil_rows = []
    csize = min(n, len(ceil_pool))
    for i in range(min(reps, 100)):
        sub = random.Random(f"{seed}:ceil:{i}").sample(list(ceil_pool), csize)
        ceil_rows.append(bg.distances(sub, truth))
    ceiling: dict = {m: {"mean": statistics.fmean(r[m] for r in ceil_rows),
                   "sd": statistics.pstdev([r[m] for r in ceil_rows]),
                   "ci": list(percentile_ci([r[m] for r in ceil_rows]))} for m in sty.MEASURES}
    ceiling["mean"] = statistics.fmean(sty.mean_distance(r) for r in ceil_rows)
    ceil_sample = random.Random(f"{seed}:ceil:0").sample(list(ceil_pool), csize)
    ratings = elo(truth, outputs, ceil_pool, bg, seed=seed, rounds=elo_rounds)
    gp = gapmod.report(truth, runs or {n_: [outputs[n_]] for n_ in names}, pool, seed=seed, reps=reps, noise_pool=noise_pool)
    return {
        "cases": n, "pool": len(pool), "background": {"size": bg.size, "chunks": bg.chunks},
        "configs": [s.__dict__ for s in scored],
        "truth_features": sty.surface_features(truth), "ceiling_features": sty.surface_features(ceil_sample),
        "ceiling": ceiling, "elo": ratings, "gap": gp,
        "delta_population": len(population or []) if bg.population_based else 0,
        "notes": ([f"only {len(pool)} real replies before the cut: the noise yardstick and the ceiling share them"]
                  if len(pool) < 40 else []) +
                 ([] if bg.population_based else
                  ["no population of other writers was given, so Delta is z-scored against the owner's own samples: it measures noise "
                   "and sits near 1 for everything; ignore the Delta column"]),
    }


def elo(truth: Sequence[Reply], outputs: dict[str, Sequence[Reply]], ceil_pool: Sequence[Reply],
        bg: sty.Background, *, seed: int = 1, rounds: int = 300, subset: int | None = None, k_factor: float = 16.0
        ) -> dict:
    """Style Elo, with the owner's second sample as one more player. Returns {"ratings": {name: rating},
    "order": [names best first], "win_share": {"A|B": share of A's games won}, "matches": n}."""
    n = len(truth)
    sub = min(subset or max(4, n // 3), n)
    players = list(outputs) + [OWNER2]
    rating = {p: 1000.0 for p in players}
    rng = random.Random(f"{seed}:elo")
    share: dict[tuple[str, str], list[float]] = {}
    pairs_all = list(itertools.combinations(players, 2))
    for _ in range(rounds):
        idx = rng.sample(range(n), sub)
        target = pick(truth, idx)
        d: dict[str, dict] = {}
        for p in players:
            put = rng.sample(list(ceil_pool), min(sub, len(ceil_pool))) if p == OWNER2 else pick(outputs[p], idx)
            d[p] = bg.distances(put, target)
        pairs = list(pairs_all)
        rng.shuffle(pairs)
        for a, b in pairs:
            s = sum(1.0 if d[a][m] < d[b][m] else 0.5 if d[a][m] == d[b][m] else 0.0 for m in sty.MEASURES) / len(sty.MEASURES)
            exp = 1.0 / (1.0 + 10 ** ((rating[b] - rating[a]) / 400))
            rating[a] += k_factor * (s - exp)
            rating[b] -= k_factor * (s - exp)
            share.setdefault((a, b), []).append(s)
    order = sorted(players, key=lambda p: -rating[p])
    return {"ratings": {p: round(rating[p], 1) for p in players}, "order": order, "matches": rounds * len(pairs_all),
            "subset": sub, "rounds": rounds,
            "win_share": {f"{a}|{b}": round(statistics.fmean(v), 3) for (a, b), v in share.items()}}


# ---------------------------------------------------------------------------------------------- judge tally
def judge_summary(rows: list[dict]) -> dict:
    """rows: {"valid": bool, "correct": bool|None}. accuracy 0.5 = the judge can't tell real from generated."""
    ok = [r for r in rows if r.get("valid")]
    hits = sum(1 for r in ok if r.get("correct"))
    lo, hi = wilson(hits, len(ok))
    return {"judged": len(rows), "valid": len(ok), "accuracy": (hits / len(ok)) if ok else None, "ci95": [lo, hi],
            "fooled": len(ok) - hits}


# ---------------------------------------------------------------------------------------------- markdown
def _f(x: float | None, nd: int = 2) -> str:
    return "-" if x is None or (isinstance(x, float) and math.isnan(x)) else f"{x:.{nd}f}"


def _gap_cell(v: float) -> str:
    return f"**{v:+.1f} !**" if abs(v) > gapmod.GAP_FLAG else f"{v:+.1f}"


def _window_words(meta: dict) -> str:
    """'the last 60 days before the cut' / 'the whole pre-cut history', from meta['calib_window'] (dataset.Window.info())."""
    w = meta.get("calib_window") or {}
    days = w.get("days")
    return "the whole history before the cut" if not days else f"the last {days:g} days before the cut"


def markdown(meta: dict, res: dict, judge: dict[str, dict] | None = None) -> str:
    """The report. It holds numbers and feature values only, no message text."""
    g = res["gap"]
    k = g["runs"]
    L = ["# Persona benchmark", ""]
    if meta.get("fake"):
        L += ["> **FAKE MODEL OUTPUT.** The replies scored below came from a stand-in, not a model. The numbers show the "
              "pipeline works and mean nothing about any configuration.", ""]
    L += [f"- created: {meta.get('created', '')}  |  run: {meta.get('kind', '')}  |  seed {meta.get('seed')}  |  "
          f"runs per configuration: {k}",
          f"- held out: {meta.get('holdout', '')}; {res['cases']} cases, {meta.get('friends', '?')} friends; "
          f"{res['pool']} earlier real replies for the yardstick and the ceiling; {g['noise_replies']} of them ({_window_words(meta)}) "
          f"for the noise" + (" and the calibration block" if meta.get("calibration") else ""),
          ""]
    ref = g["reference"]
    L += ["## Feature gap (the ranking)", "",
          f"Per chat feature: |configuration - the owner's real held-out replies| / the feature's sd over {g['reps']} bootstrap "
          f"resamples of {g['size']} of the owner's real replies from {_window_words(meta)}. 1.0 = as far off as the owner's own sampling "
          f"noise. Mean over {len(g['noise_sd'])} features, each cut at {g['cap']:.0f}; a feature over {g['flag']:.0f} is flagged (!). "
          f"Lower is better; two real samples of the same person land near {ref['mean']:.2f}, not 0.", "",
          "| rank | configuration | gap | run-to-run sd | runs (range) | features over " + f"{g['flag']:.0f} | vs first (diff, 2 se rule) |",
          "|---|---|---|---|---|---|---|"]
    for i, name in enumerate(g["order"], 1):
        c = g["configs"][name]
        sd = "-" if c["sd"] is None else f"{c['sd']:.2f}"
        rng = f"{c['n']} ({c['min']:.2f}..{c['max']:.2f})" if c["n"] > 1 else "1"
        vf = c["vs_first"]
        if vf is None:
            vs = "-"
        elif vf["se"] is None:
            vs = f"{vf['diff']:+.2f}, noise unknown"
        else:
            vs = f"{vf['diff']:+.2f} (se {vf['se']:.2f}): {vf['verdict']}"
        L.append(f"| {i} | {name} | **{c['mean']:.2f}** | {sd} | {rng} | {len(c['flagged'])} | {vs} |")
    L.append(f"| _owner resampled vs held-out: what a perfect imitator scores_ | | {ref['mean']:.2f} | "
             f"{'-' if ref['sd'] is None else format(ref['sd'], '.2f')} | | - | |")
    if k > 1 and g["pooled_sd"] is not None:
        ties = ", ".join(g["tied_with_best"]) or "none"
        L += ["", f"Run-to-run noise: one run's gap moves by about {g['pooled_sd']:.2f} between runs (sd, pooled over configurations; "
              f"each configuration ran {k} times on the same cases with different seeds). A difference between two configurations "
              f"means something only if it is over {gapmod.VERDICT_SE:.0f} standard errors of that. Not distinguishable from "
              f"the best by that rule: {ties}."]
        if k < 4:
            L.append(f"With only {k} runs the noise itself is a rough estimate: read it loosely.")
    else:
        L += ["", "One run per configuration: the run-to-run noise is NOT measured here, so a difference between configurations "
              "can't be judged. Run with --repeat 2 or more."]
    names = g["order"]
    ceil = res["ceiling_features"]
    L += ["", "### Chat features", "", "Each cell: the configuration's value (mean over its runs) and, in brackets, its gap to the real "
          "held-out replies in noise units (+ = more than the owner). Bold with ! = over " + f"{g['flag']:.0f}.", "",
          "| feature | real held-out | owner sd (noise) | owner 2nd sample | " + " | ".join(names) + " |",
          "|---|---|---|---|" + "---|" * len(names)]
    for key in g["truth_features"]:
        cells = [f"{g['configs'][n]['features'][key]:.3f} ({_gap_cell(g['configs'][n]['per_feature'][key])})" for n in names]
        L.append(f"| {key} | {_f(g['truth_features'][key], 3)} | {g['noise_sd'][key]:.3f} | {_f(ceil[key], 3)} | " + " | ".join(cells) + " |")
    L.append("| **gap (mean of the above)** | | | | " + " | ".join(f"**{g['configs'][n]['mean']:.2f}**" for n in names) + " |")
    L += ["", "### Drift: how the owner's style changed", "",
          f"Each chat feature over all {g['pool_replies']} of the owner's real replies from before the cut, over the {g['noise_replies']} of the "
          f"recent window ({_window_words(meta)}; the noise{' and the calibration block' if meta.get('calibration') else ''} come{'' if meta.get('calibration') else 's'} from it), and over the real held-out replies "
          f"(the {res['cases']} cases). Raw feature values, no gap. A column far from the others is the owner's style moving. "
          "Features that depend on the sample size (distinct_opener_ratio, top_opener_share, top_closer_share, mattr, chars_sd) differ "
          "between a 60-case sample and thousands of replies even when the style didn't change: read those loosely.", "",
          "| feature | all-time pool | recent window | real held-out |", "|---|---|---|---|"]
    for key, v in g["drift"].items():
        L.append(f"| {key} | {v['all_time']:.3f} | {v['window']:.3f} | {v['held_out']:.3f} |")

    av = meta.get("avoid")
    if av:
        L += ["", "## Owner-vocabulary guard", "",
              f"Casual words the owner says in under {av['max_owner_rate']:.1%} of their messages (from {av['from_messages']} real messages "
              f"from before the cut), most generic first; listed in the system prompt of {', '.join(av['for'])}:", "",
              ", ".join(av["words"])]
        reg = meta.get("regenerations") or {}
        if reg:
            L += ["", "Regenerations (a reply with a listed word as a whole word is asked for once more; the second reply is kept):", "",
                  "| configuration | replies | regenerated | second reply still has one | first reply kept (empty or failed) |",
                  "|---|---|---|---|---|"]
            for name, d in reg.items():
                share = f"{d['regenerations']} ({d['regenerations'] / d['replies']:.0%})" if d["replies"] else "0"
                L.append(f"| {name} | {d['replies']} | {share} | {d['still_has_word']} | {d['kept_first']} |")

    c = res["ceiling"]
    L += ["", "## Not used for ranking: Delta, distortion, Elo", "",
          "On short chat replies these centroid measures reward average-sounding text (in two real runs every generated configuration "
          "beat the owner's own second sample, and the same configuration scored 0.917 in one run and 0.778 in the other), so they "
          "are shown for reference only" + (" (first run only)." if k > 1 else "."), "",
          "### Distance to the owner's real held-out replies (lower = closer)", "",
          "| configuration | cases (empty) | Delta | distortion | surface | mean | mean 95% CI | vs first (95% CI) |",
          "|---|---|---|---|---|---|---|---|"]
    for s in sorted(res["configs"], key=lambda s: s["mean"]):
        vf = s.get("vs_first")
        vs = f"{vf['mean']:+.3f} ({vf['ci'][0]:+.3f}..{vf['ci'][1]:+.3f}), closer in {vf['closer_share']:.0%}" if vf else "-"
        L.append(f"| {s['name']} | {s['cases']} ({s['empty']}) | {_f(s['distances']['delta'], 3)} | "
                 f"{_f(s['distances']['distortion'], 3)} | {_f(s['distances']['surface'], 3)} | {_f(s['mean'], 3)} | "
                 f"{_f(s['mean_ci'][0], 3)}..{_f(s['mean_ci'][1], 3)} | {vs} |")
    L.append(f"| _ceiling: the owner's second real sample_ | {res['background']['size']} | {_f(c['delta']['mean'], 3)} | "
             f"{_f(c['distortion']['mean'], 3)} | {_f(c['surface']['mean'], 3)} | {_f(c['mean'], 3)} | "
             f"sd {_f(c['delta']['sd'], 3)} / {_f(c['distortion']['sd'], 3)} / {_f(c['surface']['sd'], 3)} | - |")
    L += ["", "The ceiling is how far the owner's own text is from their other text at this sample size; a gap smaller than the CI is noise.",
          ""]
    e = res["elo"]
    L += ["### Style Elo", "", f"{e['rounds']} rounds, each on a random {e['subset']} of the {res['cases']} cases; all pairs play every "
          "round; a game is won by the side closer to the real replies on more of Delta, distortion and surface.", "",
          "| rank | player | Elo |", "|---|---|---|"]
    for i, p in enumerate(e["order"], 1):
        L.append(f"| {i} | {p} | {e['ratings'][p]:.0f} |")
    names = [s["name"] for s in res["configs"]]
    if names:
        allp = names + [OWNER2]
        L += ["", "Share of games won by the row against the column (0.5 = even):", "",
              "| | " + " | ".join(allp) + " |", "|---|" + "---|" * len(allp)]
        for a in allp:
            cells = []
            for b in allp:
                if a == b:
                    cells.append("-")
                elif f"{a}|{b}" in e["win_share"]:
                    cells.append(f"{e['win_share'][f'{a}|{b}']:.2f}")
                else:
                    cells.append(f"{1 - e['win_share'][f'{b}|{a}']:.2f}")
            L.append(f"| {a} | " + " | ".join(cells) + " |")
    if judge:
        L += ["", "## Blind judge", "", "A model saw the real reply and a generated one in random order and said which was real. "
              "50% = it can't tell; the lower the accuracy, the better for the configuration.", "",
              "| configuration | judged | accuracy (95% CI) | fooled |", "|---|---|---|---|"]
        for name, j in judge.items():
            acc = "-" if j["accuracy"] is None else f"{j['accuracy']:.0%} ({j['ci95'][0]:.0%}-{j['ci95'][1]:.0%})"
            L.append(f"| {name} | {j['valid']}/{j['judged']} | {acc} | {j['fooled']} |")
    for note in res.get("notes", []) + meta.get("notes", []):
        L += ["", f"_Note: {note}_"]
    return "\n".join(L) + "\n"
