"""Offline persona benchmark: how well does a persona configuration imitate the real writer? Dev-only (scripts\\dev is
left out of release zips).

    core\\.venv\\Scripts\\python -I -X utf8 scripts\\dev\\persona_bench\\run.py [options]

DRY RUN (the default). Copies the database to a work folder (read-only source), marks everything Connor sent in the
owner's name, holds out the most recent --holdout-days days, picks --n cases (the chat before + the incoming message ->
what the OWNER really replied), builds every prompt every configuration would send with the real reply code and a stub
client, and prints counts, token estimates (characters / 4: no local tokenizer) and the estimated cost per
configuration and in total, for the owner's reply model from settings.json, priced from connor.usage. It makes no model
call, and writes only dataset-*.jsonl and dryrun-*.json under data\\research\\persona-quality\\ (git-ignored; they hold
real text). The work folder is removed at the end.

    --fake       also scores stand-in replies written in code (no model, free): shows the report format and proves the
                 pipeline; the numbers mean nothing
    --run        REAL model calls, after printing the estimate; needs the estimate under --max-usd (default 1.00) and
                 stops when the spend reaches it. Ask the owner first: it spends their API money. (--live is the same flag)
    --judge      with --run (or --fake): a model also guesses which of the real reply and a generated one is real. OFF by default
    --repeat K   every configuration runs K times on the same cases with different seeds (default 1). The report then shows
                 the run-to-run spread of the feature gap, to judge a difference between configurations against. The dry run's
                 calls and cost, and the --max-usd gate, count all K runs

Configurations (configs.py), also called variants. Built in: a_full the pipeline as is, b_card the same with the card,
c_examples_only no profile text, habits or notes, d_bare rules and chat only. With none of the flags below you get those four.

    --configs a,c              some of the built-ins
    --variant 'name=think,thinking=1,effort=medium'
                               one more, repeatable. Keys: name profile detail(card|full) examples anchors strength note
                               effort(default|low|medium|high) thinking(0|1) provider model safety(safe|unfiltered)
                               mode(auto|draft) patches(a+b) drop_friend_notes. A key left out keeps the owner's setting
    --variants-file F          a JSON list of the same keys, or a bare name from persona_bench\\variants\\:
                                 basic       the four built-ins written out
                                 regression  current full | thinking on | examples only | laughter and emoji guidance removed
                                 calibration current full | + calibration block | examples only + calibration block |
                                             current full + calibration block on claude-sonnet-5-5
                                 ablation    why do replies drift to slang and no punctuation? current full | A rule1_plain (rule 1
                                             without its list of style words) | B friend_marked (the friend's lines tagged, one
                                             note) | C owner_lines_near (8 of the owner's lines before the ask) | D = A+B+C |
                                             E effort medium. Each is one small change to generate.py; the patches are in configs.py
                                 vocab       owner-vocabulary guard: current full | combined_abc (the best of ablation) | G avoid_words
                                             (combined_abc + one prompt line '{me} almost never uses these words, so don't: ...') | H
                                             avoid_words_check (G + one regeneration when a reply still has a listed word). The list
                                             is computed from the owner's own pre-cut replies (vocab.py) and printed by the dry run;
                                             the dry run's cost for H assumes 30% of replies are regenerated once (a guess)
                               patches(...) may also name rule1_plain, friend_marked or owner_lines_near (prompt-text edits, see configs.py) and
                               may name `calibration`: it appends "## How {me} actually texts (measured on their own
                               messages)" to the system prompt, with the owner's own rates (share of messages ending in punctuation,
                               questions, exclamations, lowercase, laughs, slang; typical length; messages per reply; opener share)
                               measured by the bench's feature code on their real replies from the --calib-days window BEFORE the
                               cut. The dry run prints it, with the window, the reply count and the drift table.
    --avoid-max-pct P          the avoid_words variants list the casual words (vocab.CANDIDATES) the owner says in under P% of their
                               recent pre-cut messages (default 0.3), most generic first, at most 12; none listed = the run stops
    --calib-days N             the owner's real replies from the N days just before the cut (default 60; 0 = everything before
                               the cut) set the calibration block's rates AND the feature gap's bootstrap noise. The owner's style
                               moves: an all-time pool is an older writer. Pre-cut only, never a held-out reply. With fewer than
                               --calib-min (default 300) replies in it the window doubles until it has enough, with a printed
                               WARNING (the whole history, if that is still short). The report's "Drift" table sets each chat
                               feature over the all-time pool, the window and the held-out replies side by side
    --n N --seed S             how many cases (default 60) and the seed that picks them. The cutoff is now minus --holdout-days, so
                               to rebuild a stored dataset's boundary pass --cutoff or the hidden --now (its cutoff + the days)
    --dataset FILE             reuse the cases (ids) of a dataset-*.jsonl and its cutoff, so every run scores the same cases; --n
                               is then ignored. Keep the same --seed too: it still picks each run's retrieved examples. No dataset
                               file is written, and the dry run's record names the one reused
    --friend-label F1,F3       only these friends; F1, F2... count the owner's messages to each over the whole history
    --keep-sensitive           don't skip chats the persona's safety classifier flags (grief, health, money...)
    --character PROFILE        score a character profile against its own held-out saved lines (examples.jsonl) instead of
                               the owner's messages

THE RANKING is the feature gap (gap.py): per chat feature (length, bursts, lowercase, end punctuation, emoji, laughter, slang,
questions, repeated openers and closers...), |configuration - real held-out| divided by that feature's sd over bootstrap
resamples of the owner's real pre-cut replies (1.0 = as far off as the owner's own sampling noise); the mean over features,
features over 2 flagged. With --repeat the spread of that mean over runs says how big a difference has to be.
Delta, distortion 3-grams and the style Elo (scoring.py, stylometry.py) stay in the report under "Not used for ranking": on
short chat text they reward average-sounding text. No POS tags: no tagger is installed.

Privacy: the console and report.md hold counts and numbers, never message text and never a name (friends are F1, F2...).
results-*.json and dataset-*.jsonl hold real text and stay in data\\research\\persona-quality\\.

Not proven: no model has run through this. See the CAVEATS in cli.py: the profile files are not held out, one real reply
per case is a noisy target, and the stylometry is a measure of how it is written, not of whether it sounds like the owner.
"""
import contextlib
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))      # scripts\dev, so `persona_bench` imports

if __name__ == "__main__":
    with contextlib.suppress(Exception):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    from persona_bench import cli
    sys.exit(cli.main())
