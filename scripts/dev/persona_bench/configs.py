"""The configurations a benchmark compares, and how each one is applied to the real reply path.

A configuration is a settings change (what the owner's `surface` and model settings say) plus, where the
settings can't express it, named patches. Each patch swaps ONE function of the persona code for one that returns
nothing, for the length of one reply: that is how "no style description" and "no stats guidance" are made while the
rest of the prompt is still built by the real code. A patch that no longer finds its target raises, so a renamed
function can't quietly turn a configuration into a different one.

Built in (all on the owner's profile `me`; the owner's current counts of retrieved examples and anchors stay unless
a configuration changes them):

  a_full            the pipeline as it is: master text, measured habits, notes, retrieved examples
  b_card            the same with the short card instead of the master (detail card)
  c_examples_only   the rules, the chat and the retrieved examples; no profile text, no measured habits, no
                    laughter or emoji guidance, no per-friend notes
  d_bare            the rules and the chat only: c, plus no retrieved examples and no older moments

Variants of your own (the same thing, a configuration written by hand), from `--variant 'name=x,k=v,...'`
(repeatable) or `--variants-file f.json` (a JSON list of objects, or {"variants": [...]}; `--configs-file` is the same
flag). A bare name such as `regression` or `basic` is looked up in persona_bench/variants/. Keys:

  name, desc
  profile detail(card|full) examples(0-11) anchors(0-3) strength(light|full) name_mode(keep|adopt) note
                    the owner's `surface` settings; each may also sit inside a nested "surface": {...}
  effort(default|low|medium|high) thinking(0|1) provider model
                    the reply model's settings
  safety(safe|unfiltered)   mode(auto|draft)
                    persona_safety, and whether the friend is an auto-reply or a draft friend (default: --mode)
  patches           names from PATCHES above ("a+b" on the command line, a list in a file). `calibration` ADDS a block
                    ("## How {me} actually texts (measured on their own messages)": the owner's rates from their
                    real replies before the cut, calibration.py) to the end of the system prompt. Three edit the prompt
                    text (each is one small change to generate.py): `rule1_plain` (rule 1 without its list of style words:
                    generate.OWN_LEAD), `friend_marked` (the friend's lines tagged "(friend)" plus one note that only ME
                    lines show how ME writes: generate.build_user_content) and `owner_lines_near` (the owner's newest 8
                    real lines of this chat, before the reply instruction: generate.build_user_content). The others remove
  drop_friend_notes the owner's own notes for a friend stay out too
                    Two more are the owner-vocabulary guard (variants/vocab.json, vocab.py): `avoid_words` ADDS one line to
                    the end of the uncached system block, '{me} almost never uses these words, so don't: ...', with the
                    casual words the owner's own pre-cut replies hardly contain (build_system); `avoid_words_check` makes a
                    reply that still has one of them as a whole word be asked for once more, with a note naming it, and keeps
                    the second reply (PersonaService._limit_laughter, which does the same for laughter)

A key left out keeps the owner's current setting. `profile` is how a character profile is scored (with --character,
against its own held-out saved lines).
"""
from __future__ import annotations

import contextlib
import functools
import importlib
import inspect
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from unittest import mock

from . import vocab

SURFACE_KEYS = ("profile", "detail", "examples", "anchors", "strength", "name_mode", "note")
CONFIG_KEYS = ("name", "desc", "surface", "patches", "drop_friend_notes", "model", "provider", "effort", "thinking",
               "safety", "mode") + SURFACE_KEYS
CHOICES = {"detail": ("card", "full"), "strength": ("light", "full"), "name_mode": ("keep", "adopt"),
           "effort": ("default", "low", "medium", "high"), "safety": ("safe", "unfiltered"), "mode": ("auto", "draft")}
RANGES = {"examples": (0, 11), "anchors": (0, 3)}
VARIANTS_DIR = Path(__file__).resolve().parent / "variants"       # `--variants-file regression` means variants/regression.json

# patch name -> [(module, owner attribute path, attribute, replacement)]. The replacement takes whatever the real
# function takes and returns what "nothing" is for it.
_EMPTY = lambda *a, **k: ""                                   # noqa: E731
_NO_MOMENTS = lambda self, *a, **k: []                        # noqa: E731


class Wrap:
    """A replacement that wraps the real function instead of standing in for it: `make(real)` returns the function
    that is patched in. Resolved when the patch goes on, so it always wraps what is there at that moment."""

    def __init__(self, make):
        self.make = make


CALIBRATION = {"template": ""}        # the calibration block, `{me}` unfilled; set by set_calibration() once the pool is known


def set_calibration(template: str) -> None:
    """The text the 'calibration' patch appends, built from the owner's pre-cut replies (calibration.template)."""
    CALIBRATION["template"] = template


def _calibrated(real):
    def build_system(*a, **k):
        tpl = CALIBRATION["template"]
        if not tpl:
            raise RuntimeError("persona_bench: the 'calibration' patch has no block to append (configs.set_calibration was not called)")
        out = [dict(b) for b in real(*a, **k)]
        me = k["me"] if "me" in k else (a[0] if a else "")
        out[-1]["text"] = out[-1]["text"].rstrip() + "\n\n" + tpl.replace("{me}", str(me))      # the uncached block, at the end
        return out
    return build_system


# ------------------------------------------------------------------------------------------ prompt-text patches
# Three small product changes for the style-drift experiment (variants/ablation.json). Each wraps what the real code
# makes and edits the text, and each raises when the text it expects is not there, so a reworded rule can't turn the
# configuration into a copy of the baseline.
GEN = "connor.modules.discord.persona.generate"
RULE1_OLD = "match the examples' length, casing, punctuation, slang, emoji and laughter style."
RULE1_NEW = "write it the way {me} would, matching their real lines below."
FRIEND_TAG = " (friend)"
FRIEND_NOTE = ("Only the {me} lines above show how {me} writes. The lines from {friend} are {friend}'s own words and say "
               "nothing about {me}'s style.")
OWN_LINES_N = 8
OWN_LINES_HEAD = "How {me} writes in this chat (real recent lines from {me}, oldest first):"
_NOT_TEXT = re.compile(r"^\s*\[(?:GIF|IMAGE|CARD|attachment)\b", re.I)
_MISSING = object()


def _gen():
    return importlib.import_module(GEN)


def _edit_once(text: str, old: str, new: str, patch: str, where: str) -> str:
    n = text.count(old)
    if n != 1:
        raise RuntimeError(f"persona_bench patch {patch!r}: expected its anchor text once in {where}, found it {n} times")
    return text.replace(old, new)


def _insert_before_last(text: str, anchor: str, add: str, patch: str) -> str:
    i = text.rfind(anchor)
    if i < 0:
        raise RuntimeError(f"persona_bench patch {patch!r}: {anchor.strip()!r} is no longer in the user content")
    return text[:i] + "\n\n" + add + text[i:]


def _bound(real, a, k) -> dict:
    sig = inspect.signature(real).bind(*a, **k)
    sig.apply_defaults()
    return sig.arguments


def _rule1_plain(real: str) -> str:
    """generate.OWN_LEAD with rule 1's list of style words (length, casing, punctuation, slang, emoji, laughter) replaced
    by one plain sentence. Everything else in rule 1 stays."""
    return _edit_once(real, RULE1_OLD, RULE1_NEW, "rule1_plain", "generate.OWN_LEAD")


def _friend_marked(real):
    """generate.build_user_content: every line of the friend's (the window and the older moments) reads `Name (friend):`,
    and one line before the clock says that only the ME lines show how ME writes."""
    @functools.wraps(real)                       # so a second wrapper reads the real signature through this one
    def build_user_content(*a, **k):
        g = _bound(real, a, k)
        recent, related = g["recent"] or [], g.get("related") or []
        shown = [*recent[-_gen().RECENT_IN_PROMPT:], *(m for grp in related for m in grp)]
        was = [(m, m.get("name", _MISSING)) for m in shown if m.get("author") != "me"]
        for m, old in was:
            m["name"] = f"{old if old is not _MISSING and old else g['friend']}{FRIEND_TAG}"
        try:
            out = real(*a, **k)
        finally:
            for m, old in was:                   # the caller's own message dicts go back as they were
                if old is _MISSING:
                    m.pop("name", None)
                else:
                    m["name"] = old
        note = FRIEND_NOTE.format(me=g["me_label"], friend=g["friend"])
        return _insert_before_last(out, "\n\nCurrent time: ", note, "friend_marked")
    return build_user_content


def _owner_lines_near(real):
    """generate.build_user_content: a short block right before the reply instruction with the owner's newest OWN_LINES_N
    real lines of this chat. It reads only `recent`, the lines before the incoming message that the prompt shows already,
    so a held-out reply or anything after it can't be in it; lines the persona itself sent stay out."""
    @functools.wraps(real)                       # so a second wrapper reads the real signature through this one
    def build_user_content(*a, **k):
        g = _bound(real, a, k)
        G = _gen()
        out = real(*a, **k)
        me = g["me_label"]
        mine = [" ".join(str(m.get("text") or "").split())[:200] for m in (g["recent"] or [])[-G.RECENT_IN_PROMPT:]
                if m.get("author") == "me" and not G.sent_by_you(m)]
        mine = [t for t in mine if t and not _NOT_TEXT.match(t)][-OWN_LINES_N:]
        if not mine:
            return out
        block = OWN_LINES_HEAD.format(me=me) + "\n" + "\n".join(f"- {t}" for t in mine)
        return _insert_before_last(out, f"\n\nWrite {me}'s next reply as JSON.", block, "owner_lines_near")
    return build_user_content


# ------------------------------------------------------------------------------------------ owner-vocabulary guard
# Variants G and H (variants/vocab.json). The words come from the owner's pre-cut replies (vocab.owner_avoid_words) and are
# set once per run by the CLI. G: one line at the end of the uncached system block. H: G + the reply is looked at after the
# laughter step and regenerated once when it has a listed word, the same way PersonaService._limit_laughter regenerates.
SVC = "connor.modules.discord.persona.service"
AVOID = {"words": ()}


def set_avoid_words(words) -> None:
    """The words the 'avoid_words' line lists and the 'avoid_words_check' regeneration looks for (vocab.owner_avoid_words)."""
    AVOID["words"] = tuple(words)


def _avoid_words(real):
    def build_system(*a, **k):
        words = AVOID["words"]
        if not words:
            raise RuntimeError("persona_bench: the 'avoid_words' patch has no words to list (configs.set_avoid_words was not called, or the list is empty)")
        out = [dict(b) for b in real(*a, **k)]
        me = k["me"] if "me" in k else (a[0] if a else "")
        out[-1]["text"] = out[-1]["text"].rstrip() + "\n\n" + vocab.line(words).replace("{me}", str(me))      # the uncached block, at the end
        return out
    return build_system


def _avoid_check(real):
    """PersonaService._limit_laughter, then one more look: a reply with a listed word as a whole word is asked for again,
    once, with a note naming the word(s). The second reply is kept even if it still has one, unless it is empty (no
    messages, no GIF, image or card): then the first stays. A reply is never emptied."""
    @functools.wraps(real)
    async def limit_laughter(*a, **k):
        g = _bound(real, a, k)
        reply = await real(*a, **k)
        words = AVOID["words"]
        hits = vocab.found(reply.messages, words)
        if not hits:
            return reply
        self = g["self"]
        G = _gen()
        me = self.core.settings.s.general.user_name or "the user"
        content = g["content"]
        note = vocab.nudge(me, hits)
        more = content + [{"type": "text", "text": note.strip()}] if isinstance(content, list) else content + "\n\n" + note
        try:
            again = await G.generate_reply(g["client"], g["model"], g["system"], more,
                                           incoming_text=str((g["incoming"] or {}).get("text", "")), auto=g["auto"],
                                           extra=g["extra"], unfiltered=self.unfiltered)
        except Exception:                                  # noqa: BLE001 - the first reply stands
            reply.guards.append(vocab.G_FAILED)
            return reply
        if not (again.messages or again.gif or again.image or again.card):
            reply.guards.append(vocab.G_EMPTY)
            return reply
        again.guards.append(vocab.G_REGEN)
        if vocab.found(again.messages, words):
            again.guards.append(vocab.G_STILL)
        return again
    return limit_laughter


# neutral_rules: the shared rules quote casual phrases ("gg", "ye", "lemme find one", "idk maybe"...) and call the style
# "texting style"; every configuration keeps them, and every configuration over-uses casual words. This takes the
# quoted phrases and the casual framing out of the rule text (generate.OWN_LEAD, SHARED_RULES*, AUTO_RULES*), and
# changes nothing else. Each pair below must match at least one of the texts it is applied to.
NEUTRAL_EDITS = (
    ("in their exact personal texting style.", "in the way they really write."),
    (' unless it is a stock reaction ("gg", "ye", "nice").', " unless it is a stock reaction of theirs."),
    ('Don\'t say you\'ll do something in a moment ("one sec", "lemme find one", "gimme a sec", "what kind?") - do it '
     'now in this reply or casually say no.',
     "Don't say you'll do something in a moment or ask which kind - do it now in this reply or say no."),
    ('stay casual and non-committal the way {me} would ("idk maybe", "lemme check later", "we\'ll see") -',
     "stay non-committal the way {me} would -"),
)


def _neutral(real: str) -> str:
    out = real
    for old, new in NEUTRAL_EDITS:
        out = out.replace(old, new)
    if out == real:
        raise RuntimeError("persona_bench patch 'neutral_rules': none of its phrases is in this rule text any more")
    return out


PATCHES: dict[str, list[tuple[str, str, str, object]]] = {
    # the shared rules without their quoted casual phrases (see NEUTRAL_EDITS); maps to the rule text in generate.py
    "neutral_rules": [(GEN, "", "OWN_LEAD", Wrap(_neutral)), (GEN, "", "SHARED_RULES", Wrap(_neutral)),
                      (GEN, "", "SHARED_RULES_UNFILTERED", Wrap(_neutral)), (GEN, "", "AUTO_RULES", Wrap(_neutral)),
                      (GEN, "", "AUTO_RULES_UNFILTERED", Wrap(_neutral))],
    "no_profile_text": [("connor.personas.voice", "", "own_profile_text", _EMPTY)],
    "no_stats_brief": [("connor.modules.discord.persona.analyze", "", "stats_brief", _EMPTY)],
    "no_style_guidance": [("connor.modules.discord.persona.generate", "", "laughter_guidance", _EMPTY),
                          ("connor.modules.discord.persona.generate", "", "emoji_guidance", _EMPTY)],
    "no_friend_notes": [("connor.personas.store", "", "friend_notes", _EMPTY)],
    "no_older_moments": [("connor.modules.discord.persona.service", "PersonaService", "_related", _NO_MOMENTS)],
    # adds, instead of removing: build_system's answer gets the owner's measured rates at the end of its last block
    "calibration": [("connor.modules.discord.persona.generate", "", "build_system", Wrap(_calibrated))],
    # prompt-text edits (variants/ablation.json); each maps to one product change in generate.py
    "rule1_plain": [(GEN, "", "OWN_LEAD", Wrap(_rule1_plain))],                    # OWN_LEAD: rule 1 loses its list of style words
    "friend_marked": [(GEN, "", "build_user_content", Wrap(_friend_marked))],      # build_user_content: the friend's lines tagged + a note
    "owner_lines_near": [(GEN, "", "build_user_content", Wrap(_owner_lines_near))],  # build_user_content: 8 of ME's lines before the ask
    # owner-vocabulary guard (variants/vocab.json)
    "avoid_words": [(GEN, "", "build_system", Wrap(_avoid_words))],                 # build_system: one 'don't use these' line at the end
    "avoid_words_check": [(SVC, "PersonaService", "_limit_laughter", Wrap(_avoid_check))],   # one regeneration when a reply has a listed word
}


@dataclass
class Config:
    name: str
    desc: str = ""
    surface: dict = field(default_factory=dict)       # overrides of settings.modules.discord.surface
    patches: tuple = ()
    drop_friend_notes: bool = False                   # the owner's own notes for a friend (Discord Setup) stay out too
    model: str | None = None
    provider: str | None = None
    effort: str | None = None
    thinking: bool | None = None
    safety: str | None = None                         # persona_safety
    mode: str | None = None                           # auto | draft friend; None = the run's --mode

    def settings_patch(self) -> dict:
        d: dict = {}
        if self.surface:
            d["surface"] = dict(self.surface)
        for attr, key in (("effort", "persona_effort"), ("thinking", "persona_thinking"),
                          ("provider", "persona_provider"), ("model", "persona_model"), ("safety", "persona_safety")):
            if getattr(self, attr) is not None:
                d[key] = getattr(self, attr)
        return {"modules": {"discord": d}}


def _no_profile() -> tuple:
    return ("no_profile_text", "no_stats_brief", "no_style_guidance", "no_friend_notes")


BUILTIN: tuple[Config, ...] = (
    Config("a_full", "the pipeline as it is: master text, measured habits, notes, retrieved examples",
           surface={"profile": "me", "detail": "full"}),
    Config("b_card", "the same with the short card instead of the master", surface={"profile": "me", "detail": "card"}),
    Config("c_examples_only", "rules, chat and retrieved examples; no style description, no measured habits, no notes",
           surface={"profile": "me", "detail": "full"}, patches=_no_profile(), drop_friend_notes=True),
    Config("d_bare", "rules and chat only: no profile, no habits, no notes, no examples, no older moments",
           surface={"profile": "me", "detail": "full", "examples": 0, "anchors": 0},
           patches=_no_profile() + ("no_older_moments",), drop_friend_notes=True),
)


def builtin(names: list[str] | None = None) -> list[Config]:
    """The built-in configurations, all of them or the named ones (a letter, a prefix or the full name)."""
    if not names:
        return list(BUILTIN)
    out = []
    for n in names:
        hit = [c for c in BUILTIN if c.name == n or c.name.startswith(n + "_") or c.name.startswith(n)]
        if len(hit) != 1:
            raise ValueError(f"configuration {n!r}: known are {', '.join(c.name for c in BUILTIN)}")
        out.append(hit[0])
    return out


def _truthy(v) -> bool:
    return v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on")


def _checked(name: str, key: str, val):
    """One surface or setting value, converted and range or choice checked."""
    if key in RANGES:
        try:
            val = int(val)
        except (TypeError, ValueError):
            raise ValueError(f"{name}: {key} must be a whole number") from None
        lo, hi = RANGES[key]
        if not lo <= val <= hi:
            raise ValueError(f"{name}: {key} must be {lo} to {hi}")
        return val
    val = str(val)
    if key in CHOICES and val not in CHOICES[key]:
        raise ValueError(f"{name}: {key} must be one of {', '.join(CHOICES[key])}")
    return val


def from_dict(raw: dict, index: int = 0) -> Config:
    bad = sorted(set(raw) - set(CONFIG_KEYS))
    if bad:
        raise ValueError(f"configuration {index}: unknown key(s) {', '.join(bad)}; known: {', '.join(CONFIG_KEYS)}")
    name = str(raw.get("name") or f"cfg{index}")
    surface = dict(raw.get("surface") or {})
    extra = sorted(set(surface) - set(SURFACE_KEYS))
    if extra:
        raise ValueError(f"configuration {name}: unknown surface key(s) {', '.join(extra)}; known: {', '.join(SURFACE_KEYS)}")
    surface.update({k: raw[k] for k in SURFACE_KEYS if k in raw})          # a flat key wins over the nested one
    surface = {k: _checked(f"configuration {name}", k, v) for k, v in surface.items()}
    patches = raw.get("patches") or ()
    if isinstance(patches, str):
        patches = [x.strip() for x in patches.replace("+", ",").split(",") if x.strip()]
    patches = tuple(patches)
    unknown = [p for p in patches if p not in PATCHES]
    if unknown:
        raise ValueError(f"configuration {name}: unknown patch(es) {', '.join(unknown)}; known: {', '.join(PATCHES)}")
    th = raw.get("thinking")
    one = {k: (None if raw.get(k) is None else _checked(f"configuration {name}", k, raw[k])) for k in ("effort", "safety", "mode")}
    return Config(name=name, desc=str(raw.get("desc") or ""), surface=surface, patches=patches,
                  drop_friend_notes=_truthy(raw.get("drop_friend_notes", False)), model=raw.get("model"),
                  provider=raw.get("provider"), effort=one["effort"], thinking=None if th is None else _truthy(th),
                  safety=one["safety"], mode=one["mode"])


def parse_spec(spec: str) -> dict:
    """'name=a,detail=card,examples=0' -> a dict for from_dict. No commas inside a value (use a file for a long note)."""
    out: dict = {}
    for part in spec.split(","):
        if part.strip():
            k, sep, val = part.partition("=")
            if not sep:
                raise ValueError(f"variant {spec!r}: expected key=value pairs")
            out[k.strip()] = val.strip()
    return out


def resolve_file(arg: str) -> Path:
    """A path, or the bare name of a file in variants/ (`regression` or `regression.json`)."""
    p = Path(arg)
    if p.is_file():
        return p
    if not p.parent.parts or p.parent == Path("."):
        for cand in (VARIANTS_DIR / arg, VARIANTS_DIR / f"{arg}.json"):
            if cand.is_file():
                return cand
    known = ", ".join(sorted(x.stem for x in VARIANTS_DIR.glob("*.json")))
    raise ValueError(f"no variants file {arg!r} (built-in: {known or 'none'})")


def ensure_unique(configs: list[Config]) -> list[Config]:
    names = [c.name for c in configs]
    dup = sorted({n for n in names if names.count(n) > 1})
    if dup:
        raise ValueError(f"configuration names must be different: {', '.join(dup)} given twice")
    return configs


def from_raws(raws: list[dict]) -> list[Config]:
    return ensure_unique([from_dict(r, i) for i, r in enumerate(raws, 1)])


def load_file(path: str | Path) -> list[Config]:
    data = json.loads(resolve_file(str(path)).read_text(encoding="utf-8"))
    raws = data.get("variants", data.get("configs")) if isinstance(data, dict) else data
    if not isinstance(raws, list):
        raise ValueError("a variants file is a JSON list of objects, or {\"variants\": [...]}")
    return from_raws(raws)


def check_patch_targets() -> list[str]:
    """Names of patches whose target no longer exists in the persona code (empty = all good)."""
    missing = []
    for name, parts in PATCHES.items():
        for mod, owner, attr, _ in parts:
            try:
                obj = importlib.import_module(mod)
                if owner:
                    obj = getattr(obj, owner)
                getattr(obj, attr)
            except (ImportError, AttributeError):
                missing.append(f"{name}: {mod}.{owner + '.' if owner else ''}{attr}")
    return missing


@contextlib.contextmanager
def patched(names: tuple):
    """The named patches in force for the block."""
    with contextlib.ExitStack() as stack:
        for name in names:
            for mod, owner, attr, repl in PATCHES[name]:
                obj = importlib.import_module(mod)
                if owner:
                    obj = getattr(obj, owner)
                if not hasattr(obj, attr):
                    raise RuntimeError(f"persona_bench patch {name!r}: {mod}.{owner + '.' if owner else ''}{attr} is gone")
                if isinstance(repl, Wrap):
                    repl = repl.make(getattr(obj, attr))
                stack.enter_context(mock.patch.object(obj, attr, repl))
        yield
