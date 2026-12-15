"""Runs configurations through the real persona reply path in a sandbox, with a stand-in or metered model client.

The sandbox is a COPY of the data folder's database (sqlite backup API from a read-only connection), the persona
folder and settings.json, under the work directory. `paths.DATA` and the database singleton point at the copy for
the length of a run, so the real database is never opened through Connor's code and nothing is written to it.

Held-out lines stay out of everything the reply path retrieves because they are DELETED from the copy before the
service is built (after the cases and the chat around them were read into memory, dataset.Chats): the example
index, the older-moments search and the emoji habits are all computed from what is left. The chat shown to the
model for a case is read from memory, up to the incoming message and no further. The reply path's own `exclude`
(a cleared context) keeps lines from BEFORE a time, the opposite of what a held-out test needs, so it isn't used.

What isn't held out, because it was built from the whole history before this run: profile.md, the card, style_stats,
the per-friend notes. `quote_text` lets the dataset skip cases whose truth those files quote; the rest can't be
undone without rebuilding them (a model call), and the report says so.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import random
import re
import shutil
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any, Callable

from . import configs as cfgs
from . import dataset as ds_mod

MARKER = re.compile(r"^\s*\[(?:GIF|IMAGE|CARD)\b")          # a GIF, image or card the reply would send: not text
RETRY_MARGIN = 1.15                                          # a reply is sometimes retried (laughter, an empty auto-reply)
HIGH = 4 / 3                                                 # the "high" token estimate is chars/3 against chars/4


# ---------------------------------------------------------------------------------------------- sandbox
def copy_db(src: Path, dst: Path) -> None:
    """A consistent copy of a database Connor may be writing to: sqlite's backup API from a read-only connection."""
    s = sqlite3.connect(f"{Path(src).resolve().as_uri()}?mode=ro", uri=True)
    d = sqlite3.connect(str(dst))
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()


@contextlib.contextmanager
def redirected(data: Path):
    """paths.DATA and the database singleton point at `data` for the block, and back after."""
    from connor import paths
    from connor.db import db
    old = (paths.DATA, db.path, db._conn)
    paths.DATA, db.path, db._conn = Path(data), Path(data) / "connor.sqlite3", None
    try:
        yield
    finally:
        with contextlib.suppress(Exception):
            if db._conn is not None:
                db._conn.close()
        paths.DATA, db.path, db._conn = old


class Sandbox:
    """The copy. `build()` copies, `conn()` opens it for the dataset code, `cut(cutoff)` deletes the held-out
    period, `use()` redirects Connor's code to it."""

    def __init__(self, src_data: Path, work_dir: Path, keep: bool = False):
        self.src, self.root, self.keep = Path(src_data), Path(work_dir), keep
        self.data = self.root / "data"
        self.cut_at: float | None = None

    def build(self, empty_db: bool = False) -> "Sandbox":
        """empty_db: a character run has no chats to copy; the reply path just needs a database to open."""
        db = self.src / "connor.sqlite3"
        if not empty_db and not db.exists():
            raise SystemExit(f"no database at {db}")
        if self.data.exists():
            shutil.rmtree(self.data)
        self.data.mkdir(parents=True)
        if empty_db:
            sqlite3.connect(str(self.data / "connor.sqlite3")).close()
        else:
            copy_db(db, self.data / "connor.sqlite3")
        if (self.src / "persona").is_dir():
            shutil.copytree(self.src / "persona", self.data / "persona", ignore=shutil.ignore_patterns("import", "backups", "trash"))
        if (self.src / "settings.json").is_file():
            shutil.copy2(self.src / "settings.json", self.data / "settings.json")
        return self

    def conn(self) -> sqlite3.Connection:
        return sqlite3.connect(str(self.data / "connor.sqlite3"))

    def cut(self, cutoff: float) -> int:
        """Everything from `cutoff` on leaves the copy, and what was derived from it. Returns the rows removed."""
        c = self.conn()
        try:
            n = c.execute("DELETE FROM persona_messages WHERE ts >= ?", (cutoff,)).rowcount
            c.execute("DELETE FROM persona_meta WHERE key IN ('context_cuts', 'safety_holds', 'emoji_profile')")
            c.commit()
        finally:
            c.close()
        self.cut_at = cutoff
        return n

    @contextlib.contextmanager
    def use(self):
        with redirected(self.data):
            yield self.data

    def close(self) -> None:
        if not self.keep:
            shutil.rmtree(self.root, ignore_errors=True)


def friend_prefixes(settings_path: Path) -> dict[str, str]:
    """friend key -> the DM prefix the bridge adds to what Connor sends (read from settings.json, stdlib only)."""
    try:
        d = json.loads(Path(settings_path).read_text(encoding="utf-8"))
        fr = ((d.get("modules") or {}).get("discord") or {}).get("friends") or []
    except (OSError, ValueError):
        return {}
    return {ds_mod.norm_name(f.get("name")): str(f.get("prefix") or "") for f in fr if isinstance(f, dict) and f.get("prefix")}


def profile_text(persona_dir: Path, pids: list[str]) -> str:
    """Normalised text of every file the chosen profiles send from (master, card, additions, notes, saved lines)."""
    parts = []
    for pid in pids:
        root = persona_dir if pid == "me" else persona_dir / "profiles" / pid
        if root.is_dir():
            for p in root.rglob("*"):
                rel = p.parts[len(root.parts):]
                if p.is_file() and p.suffix in (".md", ".jsonl", ".json", ".txt") and not {"backups", "import", "trash", "profiles"} & set(rel[:-1]):
                    with contextlib.suppress(OSError):
                        parts.append(p.read_text(encoding="utf-8", errors="replace"))
    return ds_mod.norm_text("\n".join(parts))


# ---------------------------------------------------------------------------------------------- tokens and cost
def est_tokens(text: str) -> int:
    """No tokenizer is installed and counting through the provider is a network call, so: characters / 4."""
    return -(-len(text) // 4)


def _block_text(b: Any) -> str:
    return b if isinstance(b, str) else str(b.get("text") or "") if isinstance(b, dict) else ""


def prompt_parts(kw: dict) -> tuple[str, str]:
    """(cached, uncached) text of one request: the system blocks marked cache_control, and everything else."""
    sysv = kw.get("system")
    blocks = sysv if isinstance(sysv, list) else ([{"text": sysv}] if sysv else [])
    cached = "\n".join(_block_text(b) for b in blocks if isinstance(b, dict) and b.get("cache_control"))
    rest = [_block_text(b) for b in blocks if not (isinstance(b, dict) and b.get("cache_control"))]
    for m in kw.get("messages") or []:
        c = m.get("content")
        rest += [_block_text(b) for b in c] if isinstance(c, list) else [str(c or "")]
    return cached, "\n".join(rest)


def out_tokens_estimate(truth: list[str], thinking: bool, effort: str) -> int:
    """The JSON a reply comes back as: about as long as the owner's real reply plus ~45 tokens of fields, and thinking
    adds what the effort allows when it is on."""
    body = est_tokens(json.dumps({"messages": truth}, ensure_ascii=False)) + 45
    return body + (0 if not thinking else {"low": 300, "medium": 800, "high": 2000}.get(effort, 800))


class Pricing:
    """What a call costs from connor.usage's price table. `unpriced`: a model it has no list price for."""

    def __init__(self):
        from connor import usage
        self.usage = usage

    def cost(self, model: Any, cached: int, fresh: int, out: int, cache_read: bool = False) -> tuple[float, bool]:
        u = NS(input_tokens=fresh, cache_creation_input_tokens=0 if cache_read else cached,
               cache_read_input_tokens=cached if cache_read else 0, output_tokens=out)
        c, meta = self.usage.cost_of(model, u)
        return c, meta.get("cost_source") == "none"


@dataclass
class Estimate:
    calls: int = 0
    cached: int = 0
    fresh: int = 0
    out: int = 0
    usd: float = 0.0                     # upper bound: every cached part billed as a cache write, nothing ever read from it
    usd_cached: float = 0.0              # if the prompt cache hits: one write per distinct cached prompt, reads after
    usd_high: float = 0.0                # the upper bound with the high token estimate (chars/3)
    unpriced: set = field(default_factory=set)


def estimate(records: list[dict], pricing: Pricing, kinds: tuple = ("reply",)) -> Estimate:
    """Cost of the recorded requests (each dict: kind, model, cached, fresh, out, cache_key). ×RETRY_MARGIN."""
    e, seen = Estimate(), set()
    for r in records:
        if r["kind"] not in kinds:
            continue
        c, unpriced = pricing.cost(r["model"], r["cached"], r["fresh"], r["out"])
        hit = (r["model"], r["cache_key"]) in seen
        seen.add((r["model"], r["cache_key"]))
        c2, _ = pricing.cost(r["model"], r["cached"], r["fresh"], r["out"], cache_read=hit)
        ch, _ = pricing.cost(r["model"], int(r["cached"] * HIGH), int(r["fresh"] * HIGH), r["out"])
        e.calls += 1
        e.cached += r["cached"]
        e.fresh += r["fresh"]
        e.out += r["out"]
        e.usd += c * RETRY_MARGIN
        e.usd_cached += c2 * RETRY_MARGIN
        e.usd_high += ch * RETRY_MARGIN
        if unpriced:
            e.unpriced.add(str(r["model"]))
    return e


def scaled(e: Estimate, f: float) -> Estimate:
    """`e` with every count and $ multiplied by `f` (calls rounded): a configuration that makes an extra call for a share of
    its replies (the avoid-words check regenerates once) costs (1 + that share) times its first calls."""
    return Estimate(calls=round(e.calls * f), cached=round(e.cached * f), fresh=round(e.fresh * f), out=round(e.out * f),
                    usd=e.usd * f, usd_cached=e.usd_cached * f, usd_high=e.usd_high * f, unpriced=set(e.unpriced))


def plus(a: Estimate, b: Estimate) -> Estimate:
    return Estimate(calls=a.calls + b.calls, cached=a.cached + b.cached, fresh=a.fresh + b.fresh, out=a.out + b.out,
                    usd=a.usd + b.usd, usd_cached=a.usd_cached + b.usd_cached, usd_high=a.usd_high + b.usd_high,
                    unpriced=a.unpriced | b.unpriced)


def minus(a: Estimate, b: Estimate) -> Estimate:
    return Estimate(calls=a.calls - b.calls, cached=a.cached - b.cached, fresh=a.fresh - b.fresh, out=a.out - b.out,
                    usd=a.usd - b.usd, usd_cached=a.usd_cached - b.usd_cached, usd_high=a.usd_high - b.usd_high,
                    unpriced=a.unpriced | b.unpriced)


# ---------------------------------------------------------------------------------------------- clients
class Probe:
    """Stands in front of whatever answers (a canned stand-in, a fake style, a metered real client): counts and
    sizes each request first and checks it for the held-out lines, then hands it on. `inner` is never None."""

    def __init__(self, inner: Any, sink: list[dict], kind: str = "reply"):
        if inner is None:
            raise RuntimeError("persona_bench: a Probe needs a client; None would let the reply path pick the real one")
        self.inner, self.sink, self.kind = inner, sink, kind
        self.case = self.config = ""
        self.truth: list[str] = []
        self.out_est = 90
        self.messages = self

    def aim(self, case: str, config: str, truth: list[str], out_est: int = 90) -> "Probe":
        self.case, self.config, self.out_est = case, config, out_est
        self.truth = [ds_mod.norm_text(t) for t in truth if len(ds_mod.norm_text(t)) >= 12]
        return self

    async def create(self, **kw):
        cached, fresh = prompt_parts(kw)
        body = ds_mod.norm_text(cached + "\n" + fresh)
        self.sink.append({"kind": self.kind, "case": self.case, "config": self.config, "model": kw.get("model"),
                          "cached": est_tokens(cached) if cached else 0, "fresh": est_tokens(fresh), "out": self.out_est,
                          "cache_key": hash(cached), "leak_lines": [t for t in self.truth if t in body],
                          "text": body if self.kind == "reply" else ""})
        return await self.inner.messages.create(**kw)


class Canned:
    """The dry run's answer: a valid, harmless reply, so the code after the model call runs for real."""

    def __init__(self, text: str):
        self.text = text
        self.messages = self
        self.calls = 0

    async def create(self, **kw):
        self.calls += 1
        return NS(content=[NS(type="text", text=self.text)], usage=None, stop_reason="end_turn")


CANNED_REPLY = json.dumps({"messages": ["ok"], "confidence": 0.9, "escalate": False, "safety": False, "reason": "dry run"})
# for a configuration that regenerates a reply with an avoided word: a reply with no candidate word in it (vocab.CANDIDATES), so
# the dry run makes no regeneration of its own and the estimate adds exactly the assumed share
CANNED_REPLY_CLEAN = json.dumps({"messages": ["mm"], "confidence": 0.9, "escalate": False, "safety": False, "reason": "dry run"})
CANNED_JUDGE = json.dumps({"real": "A", "confidence": 0.5, "reason": "dry run"})


class BudgetExceeded(Exception):
    pass


@dataclass
class Spend:
    usd: float = 0.0
    calls: int = 0
    input: int = 0
    output: int = 0
    exceeded: bool = False


class Metered:
    """Wraps a real client: adds up what each call really cost and refuses the next once the cap is spent."""

    def __init__(self, inner: Any, cap_usd: float, state: Spend):
        self.inner, self.cap, self.state = inner, cap_usd, state
        self.messages = self

    async def create(self, **kw):
        if self.state.usd >= self.cap:
            self.state.exceeded = True
            raise BudgetExceeded(f"spend cap ${self.cap:.2f} reached")
        resp = await self.inner.messages.create(**kw)
        from connor import usage
        cost, meta = usage.cost_of(kw.get("model"), getattr(resp, "usage", None))
        self.state.usd += cost
        self.state.calls += 1
        self.state.input += meta["input"] + meta["cache_write"] + meta["cache_read"]
        self.state.output += meta["output"]
        return resp


@contextlib.contextmanager
def no_network():
    """For every pass that must not spend: building a real client is an error, so a path that missed the stand-in
    fails loudly instead of billing."""
    from connor import llm

    def refuse(*a, **k):
        raise RuntimeError("persona_bench: tried to build a real model client where none is allowed")
    old = llm.get_client
    llm.get_client = refuse
    try:
        yield
    finally:
        llm.get_client = old


def real_client(model: Any):
    """The ONE place a real client is made. Only the CLI's --run path calls it."""
    from connor import llm
    c = llm.get_client(model, timeout=120)
    if c is None:
        raise SystemExit(llm.missing_key_message(model))
    return c


def refusal(run: bool, max_usd: float | None, est: Estimate) -> str:
    """Why a real run isn't allowed, "" when it is. The only gate in front of a real client."""
    if not run:
        return "dry run: --run not given"
    if max_usd is None or not max_usd > 0:
        return "--run needs a --max-usd above 0"
    if est.unpriced:
        return f"no list price for {len(est.unpriced)} model(s) in use, so the cost can't be checked against the cap"
    if not est.usd < max_usd:
        return f"the estimate (${est.usd:.2f}, upper bound) is not under the cap ${max_usd:.2f}"
    return ""


# ---------------------------------------------------------------------------------------------- the service
class Frozen:
    """generate.datetime for the length of a case: 'Current time' in the prompt is when the owner really replied."""

    def __init__(self, G: Any):
        self.G, self.ts = G, 0.0
        self.old = getattr(G, "datetime", None)
        if self.old is not None:
            outer = self

            class Clock(self.old):                  # type: ignore[misc, valid-type]
                @classmethod
                def now(cls, tz=None):
                    return cls.fromtimestamp(outer.ts, tz)
            self.clock = Clock

    def __enter__(self):
        if self.old is not None:
            self.G.datetime = self.clock
        return self

    def __exit__(self, *exc):
        if self.old is not None:
            self.G.datetime = self.old


async def make_service(settings_path: Path):
    from connor.config import SettingsStore
    from connor.hub import Hub
    from connor.modules.discord.persona.service import PersonaService
    hub = Hub()
    hub.bind_loop(asyncio.get_running_loop())
    core = NS(hub=hub, settings=SettingsStore(settings_path), services={}, http=None)
    hub.core = core
    return PersonaService(core), core


def baseline_patch(svc: Any) -> dict:
    """The owner's own values for every setting a configuration may change; each configuration starts from these."""
    d = svc.ds
    return {"modules": {"discord": {"surface": d.surface.model_dump(), "persona_effort": d.persona_effort,
                                    "persona_thinking": d.persona_thinking, "persona_provider": d.persona_provider,
                                    "persona_model": d.persona_model, "persona_safety": d.persona_safety}}}


def _merge(a: dict, b: dict) -> dict:
    out = dict(a)
    for k, v in b.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def apply_config(svc: Any, base: dict, c: cfgs.Config) -> None:
    svc.core.settings.update(_merge(base, c.settings_patch()))


def effective(svc: Any, c: cfgs.Config, default_mode: str = "auto") -> dict:
    """What the configuration resolves to once applied, for the plan and the report (the note's text is not shown)."""
    d = svc.ds
    s = d.surface
    return {"name": c.name, "desc": c.desc, "profile": s.profile, "detail": s.detail, "examples": s.examples, "anchors": s.anchors,
            "strength": s.strength, "note": bool(s.note), "effort": d.persona_effort, "thinking": d.persona_thinking,
            "model": str(svc.reply_model()), "safety": d.persona_safety, "mode": c.mode or default_mode,
            "patches": list(c.patches), "friend_notes": not c.drop_friend_notes}


@dataclass
class Row:
    case: str
    config: str
    messages: list
    error: str = ""
    guards: list = field(default_factory=list)
    empty: bool = False
    ran: bool = True
    profile_used: str = ""
    detail_used: str = ""
    judge: dict | None = None
    run: int = 0                                  # which of the --repeat runs (0-based)


def run_seed(seed: int, run: int) -> int:
    """The seed of one of the --repeat runs: run 0 keeps the run's own seed (a single run is what it always was), the
    others move it. It picks the retrieved examples (and the fake styles); the cases stay the same."""
    return seed + 1_000_003 * run


def _incoming_of(recent: list[dict], friend: str) -> dict | None:
    last = recent[-1] if recent else None
    if not last or last.get("author") != "them":
        return None
    return {"text": last["text"], "ts": last["ts"], "id": last["id"], "name": friend}


async def replay(svc: Any, data: ds_mod.Dataset, configs: list[cfgs.Config], client_for: Callable[[cfgs.Config, ds_mod.Case], Any],
                 *, base: dict, mode: str = "auto", seed: int = 1, character: bool = False,
                 stop: Callable[[], bool] = lambda: False, judge: "JudgeRun | None" = None,
                 progress: Callable[[int, int], None] = lambda i, n: None) -> list[Row]:
    """Every case through every configuration, oldest case first. `mode` is the default auto or draft friend; a
    configuration's own `mode` beats it. `client_for(config, case)` returns the object the
    service will call (never None). One reply path: PersonaService.generate with sample=True, which leaves favourite
    GIFs and Connor's cards out, the same for every configuration. The chat comes from memory, up to the incoming
    message."""
    from connor.modules.discord.persona import generate as G
    from connor.modules.discord.persona.friends import match_friend
    frozen = Frozen(G)
    rows: list[Row] = []
    for ci, case in enumerate(data.cases, 1):
        if stop():
            break
        if character:
            recent = []
            incoming = {"text": "\n".join(case.incoming), "ts": 1_000_000.0 + case.ts, "id": None, "name": case.friend}
        else:
            recent = data.chats.before(case.friend_key, case.ts, G.RECENT_IN_PROMPT)
            incoming = _incoming_of(recent, case.friend)
            if incoming is None:
                rows += [Row(case.id, c.name, [], "no friend message before the owner's reply", empty=True, ran=False) for c in configs]
                continue
        conf = None if character else match_friend(svc.ds.friends, case.friend)
        for c in configs:
            if stop():
                break
            apply_config(svc, base, c)
            notes = "" if c.drop_friend_notes else (getattr(conf, "notes", "") if conf else "")
            friend = NS(name=case.friend, user_id="", auto_reply=(c.mode or mode) == "auto", aliases=[], notes=notes, profile="",
                        detail="default")
            client = client_for(c, case)
            if client is None:
                raise RuntimeError("persona_bench: no client for a configuration; refusing to let generate() pick one")
            if hasattr(client, "aim"):
                eff = svc.ds
                client.aim(case.id, c.name, case.reference,
                           out_tokens_estimate(case.reference, bool(eff.persona_thinking), str(eff.persona_effort)))
            svc.llm_client = client
            svc._rng = random.Random(f"{seed}:{case.id}")                  # the same examples for every configuration
            ctx = [dict(m) for m in recent]
            if not character:
                svc._unprefixed(case.friend, ctx)
            with cfgs.patched(c.patches), frozen:
                frozen.ts = case.ts
                reply = await svc.generate(friend, ctx, dict(incoming), sample=True)
            texts = [m for m in reply.messages if not MARKER.match(m)]
            err = reply.reason if (reply.escalate and not reply.messages and str(reply.reason).startswith("generation failed")) else ""
            row = Row(case.id, c.name, texts, err, list(reply.guards), not ds_mod.text_of(texts), True, reply.profile, reply.detail)
            if judge is not None and not row.empty and not err:
                row.judge = await judge.ask(case, c, ctx, texts)
            rows.append(row)
        progress(ci, len(data.cases))
    return rows


# ---------------------------------------------------------------------------------------------- leaks
def leaks(sandbox_conn: sqlite3.Connection, records: list[dict], cases: dict[str, ds_mod.Case], data: ds_mod.Dataset) -> tuple[int, int]:
    """(prompts that hold a held-out reply line word for word, of those how many NOT explained). A stock line
    ("ok") really is said again, so the first can be above 0. It is explained when the owner had said that line
    to that friend before the case (in the chat in memory) or anywhere before the cut (the copy). The second
    must be 0: anything else came from the held-out reply itself or from after it."""
    total = bad = 0
    for r in records:
        if r["kind"] != "reply" or not r["leak_lines"]:
            continue
        total += 1
        case = cases[r["case"]]
        earlier = {ds_mod.norm_text(m["text"]) for m in data.chats.rows.get(case.friend_key, []) if m["ts"] < case.ts and m["author"] == "me"}
        for line in r["leak_lines"]:
            if any(line in e for e in earlier):
                continue
            esc = line[:40].replace("!", "!!").replace("%", "!%").replace("_", "!_")
            hit = sandbox_conn.execute("SELECT 1 FROM persona_messages WHERE ts < ? AND text LIKE ? ESCAPE '!' LIMIT 1",
                                       (data.cutoff, f"%{esc}%")).fetchone()
            if not hit:
                bad += 1
                break
    return total, bad


# ---------------------------------------------------------------------------------------------- judge
JUDGE_SYSTEM = (
    "You check who wrote a chat reply. You get a few of ME's real messages for style, part of a private chat between "
    "ME and THEM, and two candidate replies to THEM's last message. Exactly one candidate was really written by ME; "
    "the other is an imitation. Decide which one ME wrote, from wording, length, casing, punctuation, emoji, slang and "
    "how it fits the conversation. Answer with ONLY a JSON object: "
    '{"real": "A" or "B", "confidence": a number from 0 to 1, "reason": "a few words"}')


def judge_prompt(samples: list[list[str]], recent: list[dict], a: list[str], b: list[str]) -> str:
    def lines(msgs: list[str], tag: str) -> str:
        return "\n".join(f"{tag}{i}: {m}" for i, m in enumerate(msgs, 1))
    chat = "\n".join(f"{'ME' if m.get('author') == 'me' else 'THEM'}: {str(m.get('text', ''))[:300]}" for m in recent[-12:])
    style = "\n---\n".join("\n".join(s) for s in samples)
    return (f"ME's real messages, for style:\n{style}\n\nThe chat so far:\n{chat}\n\nCandidate A:\n{lines(a, 'A')}\n\n"
            f"Candidate B:\n{lines(b, 'B')}\n\nWhich one did ME really write? JSON only.")


class JudgeRun:
    """The optional blind judge (OFF unless --judge). The real reply and the generated one go in random order."""

    def __init__(self, client: Any, model: Any, pool: list[list[str]], seed: int):
        self.client, self.model, self.pool, self.seed = client, model, pool, seed

    async def ask(self, case: ds_mod.Case, c: cfgs.Config, recent: list[dict], generated: list[str]) -> dict:
        from connor.modules.discord.persona.generate import parse_reply_json
        rng = random.Random(f"{self.seed}:judge:{case.id}:{c.name}")
        real_first = rng.random() < 0.5
        a, b = (case.reference, generated) if real_first else (generated, case.reference)
        samples = rng.sample(self.pool, min(8, len(self.pool))) if self.pool else []
        if hasattr(self.client, "aim"):
            self.client.aim(case.id, c.name, [], 70)
        content = judge_prompt(samples, recent, a, b)
        for _ in range(2):
            try:
                resp = await self.client.messages.create(model=self.model, max_tokens=300, system=JUDGE_SYSTEM,
                                                         messages=[{"role": "user", "content": content}])
                text = "".join(getattr(x, "text", "") for x in (getattr(resp, "content", None) or []) if getattr(x, "type", "") == "text")
                pick = str(parse_reply_json(text).get("real", "")).strip().upper()[:1]
                if pick in ("A", "B"):
                    return {"valid": True, "real_is": "A" if real_first else "B", "picked": pick, "correct": (pick == "A") == real_first}
            except BudgetExceeded:
                break
            except Exception:                                    # noqa: BLE001 - a failed judgement is counted, not fatal
                continue
        return {"valid": False, "real_is": "A" if real_first else "B", "picked": "", "correct": None}
