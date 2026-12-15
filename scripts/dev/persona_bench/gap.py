"""The feature gap: how far a configuration's replies are from the owner's real held-out replies, in units of the
owner's own sampling noise, over the chat features of stylometry.SURFACE_FEATURES. Standard library only.

Why this and not the centroid distances (Delta, distortion, Elo): on short chat replies those reward average-sounding
text (every generated configuration beat the owner's own second real sample in two real runs, and the same
configuration scored 0.917 in one run and 0.778 in the other). A per-feature gap can't be bought that way: a reply
set that is too chatty, too lowercase or never punctuated is off on exactly those features, and says so.

    noise      one feature's sd over `reps` bootstrap resamples (with replacement) of the owner's real replies from BEFORE
               the cut, each as big as the held-out sample. A gap of 1.0 means "as far off as the owner's own sampling noise".
               The replies are the recent window (--calib-days, default 60 days before the cut), not the all-time pool: the
               owner's style moves, and the sd of an old, different style is not the sd of the one being imitated.
    drift      the same features over the all-time pool, the window and the held-out replies, side by side, for reading.
    gap        (configuration - owner's held-out) / noise, per feature, signed (+ = the configuration has more of it).
    score      the mean of |gap| over the features; each |gap| is cut at GAP_CAP so one constant feature can't decide
               it. Lower is better. Two independent samples of the same writer differ by about 1.1 noise units on
               average per feature that varies, so even a perfect imitator doesn't score 0: `reference` measures what
               it does score (the bootstrap resamples themselves against the held-out sample).

--repeat K: each configuration is run K times on the same cases with different seeds. `runs` holds one score per run,
and `sd` their spread: a difference between two configurations is judged against `pooled_sd` (the spread of one run,
pooled over configurations, so that K = 2 still has some degrees of freedom).
"""
from __future__ import annotations

import math
import random
import statistics
from dataclasses import dataclass, field
from typing import Sequence

from . import stylometry as sty

Reply = Sequence[str]
GAP_FLAG = 2.0              # a feature further than this from the owner's is flagged
GAP_CAP = 10.0              # one feature can't count for more than this many noise units in the score
SD_FLOOR = 0.05             # noise sd is at least this share of max(|owner mean|, 0.1): a feature the owner never uses isn't infinite
VERDICT_SE = 2.0            # a difference beyond this many standard errors of the run-to-run noise is "beyond noise"


@dataclass
class Noise:
    size: int
    reps: int
    mean: dict = field(default_factory=dict)
    sd: dict = field(default_factory=dict)
    rows: list = field(default_factory=list)        # the features of each resample (not written to the results)


def noise(pool: Sequence[Reply], size: int, reps: int = 200, seed: int = 1) -> Noise:
    """Bootstrap the owner's real pre-cut replies: `reps` resamples of `size` replies, with replacement."""
    pool = [r for r in pool if sty.messages(r)]
    if len(pool) < 2:
        raise ValueError("need at least 2 real replies from before the cut to measure the owner's own noise")
    if reps < 2:
        raise ValueError("need at least 2 bootstrap resamples")
    size = max(2, int(size))
    rng = random.Random(f"{seed}:gapnoise")
    rows = [sty.surface_features(rng.choices(pool, k=size)) for _ in range(int(reps))]
    n = Noise(size=size, reps=int(reps), rows=rows)
    for k in sty.SURFACE_FEATURES:
        col = [r[k] for r in rows]
        mu = statistics.fmean(col)
        n.mean[k] = mu
        n.sd[k] = max(statistics.stdev(col), SD_FLOOR * max(abs(mu), 0.1))
    return n


def gaps(features: dict, truth_features: dict, sd: dict) -> dict[str, float]:
    """Signed gap per feature in noise units, cut at +-GAP_CAP."""
    return {k: max(-GAP_CAP, min(GAP_CAP, (features[k] - truth_features[k]) / sd[k])) for k in sty.SURFACE_FEATURES}


def score_of(g: dict[str, float]) -> float:
    return statistics.fmean(abs(v) for v in g.values())


def flagged(g: dict[str, float], limit: float = GAP_FLAG) -> list[str]:
    """Features over the limit, the furthest first."""
    return sorted((k for k, v in g.items() if abs(v) > limit), key=lambda k: -abs(g[k]))


def spread(values: list[float]) -> dict:
    return {"n": len(values), "mean": statistics.fmean(values), "sd": statistics.stdev(values) if len(values) > 1 else None,
            "min": min(values), "max": max(values)}


def drift(pool: Sequence[Reply], window: Sequence[Reply], truth: Sequence[Reply]) -> dict[str, dict[str, float]]:
    """Each chat feature over the owner's whole pre-cut pool, over the recent window of it, and over the held-out replies:
    how the owner's style moved. For reading only; nothing in the score uses the held-out column."""
    a, w, h = (sty.surface_features([r for r in x if sty.messages(r)]) for x in (pool, window, truth))
    return {k: {"all_time": a[k], "window": w[k], "held_out": h[k]} for k in sty.SURFACE_FEATURES}


def report(truth: Sequence[Reply], runs: dict[str, list[Sequence[Reply]]], pool: Sequence[Reply], *, seed: int = 1,
           reps: int = 200, noise_pool: Sequence[Reply] | None = None) -> dict:
    """runs: configuration name -> its output over the cases for each run (K lists of replies, case order as in `truth`).
    noise_pool: the replies the bootstrap noise is resampled from (the recent window of `pool`); None = all of `pool`.
    Returns a JSON-able dict, see the module doc."""
    n = len(truth)
    recent = pool if noise_pool is None else noise_pool
    nz = noise(recent, n, reps, seed)
    tf = sty.surface_features(truth)
    ref = [score_of(gaps(r, tf, nz.sd)) for r in nz.rows]
    cfgs: dict[str, dict] = {}
    for name, outs in runs.items():
        feats = [sty.surface_features([list(r) for r in out]) for out in outs]
        per_run = [gaps(f, tf, nz.sd) for f in feats]
        scores = [score_of(g) for g in per_run]
        mean_gap = {k: statistics.fmean(g[k] for g in per_run) for k in sty.SURFACE_FEATURES}
        cfgs[name] = {"runs": scores, **spread(scores), "per_feature": mean_gap, "flagged": flagged(mean_gap),
                      "features": {k: statistics.fmean(f[k] for f in feats) for k in sty.SURFACE_FEATURES}}
    names = list(runs)
    dfs = sum(c["n"] - 1 for c in cfgs.values() if c["n"] > 1)
    pooled = math.sqrt(sum((c["n"] - 1) * c["sd"] ** 2 for c in cfgs.values() if c["n"] > 1) / dfs) if dfs else None
    order = sorted(names, key=lambda x: cfgs[x]["mean"])
    first = names[0] if names else ""
    for name in names:
        c = cfgs[name]
        c["vs_first"] = None
        if name != first:
            diff = c["mean"] - cfgs[first]["mean"]
            se = pooled * math.sqrt(1 / c["n"] + 1 / cfgs[first]["n"]) if pooled is not None else None
            c["vs_first"] = {"baseline": first, "diff": diff, "se": se,
                             "verdict": "unknown" if se is None else "beyond noise" if abs(diff) > VERDICT_SE * se else "within noise"}
    tied: list[str] = []
    if order:
        best = order[0]
        for name in order[1:]:
            se = pooled * math.sqrt(1 / cfgs[name]["n"] + 1 / cfgs[best]["n"]) if pooled is not None else None
            if se is not None and cfgs[name]["mean"] - cfgs[best]["mean"] <= VERDICT_SE * se:
                tied.append(name)
    k_runs = max((c["n"] for c in cfgs.values()), default=0)
    return {"cases": n, "reps": nz.reps, "size": nz.size, "runs": k_runs, "flag": GAP_FLAG, "cap": GAP_CAP,
            "noise_replies": sum(1 for r in recent if sty.messages(r)), "pool_replies": sum(1 for r in pool if sty.messages(r)),
            "drift": drift(pool, recent, truth),
            "noise_sd": nz.sd, "noise_mean": nz.mean, "truth_features": tf,
            "reference": {"mean": statistics.fmean(ref), "sd": statistics.stdev(ref) if len(ref) > 1 else None},
            "pooled_sd": pooled, "order": order, "tied_with_best": tied, "configs": cfgs}
