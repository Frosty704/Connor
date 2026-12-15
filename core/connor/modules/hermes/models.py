"""The models a Hermes session offers, and matching what was said against them.

A session reports its models in `configOptions` (the option with category "model"). A value is
`provider:model`, or `custom:<slug>:model`, and a model id can hold colons and slashes of its own
("vendor/name:free", "name:8b"). A display name is "Provider · model", or just the model for a
user-defined endpoint.

Picks by voice mustn't guess. A saved value is only ever compared exactly, and a spoken name only
acts on a clear lead: the same model through two providers, or two near names, is a question.
"""
from __future__ import annotations

import re

from ... import names

SEP = " · "
_JOINERS = re.compile(r"\s+(?:on|from|through|via|by)\s+", re.I)
# What Hermes writes into the transcript about a pick (acp_adapter/gateway_commands.py). It isn't
# part of a reply, and read out it would carry provider-prefixed ids.
_APPLIES = re.compile(r"^.{0,400} applies from your next message\.\s*$", re.S)
_REFUSED = re.compile(r"^Model switch to .{0,400} was not applied \(.{0,400}\); still using .{0,400}\.\s*$", re.S)
_SWITCHED = re.compile(r"^Model switched to: [^\n]{0,400}(?:\nProvider: [^\n]{0,200})?\s*$")
_NOT_SWITCHED = "Model not switched: "


def option(config_options: list[dict] | None) -> dict | None:
    opts = [o for o in (config_options or []) if isinstance(o, dict)]
    return next((o for o in opts if o.get("category") == "model"), None) or \
        next((o for o in opts if str(o.get("id", "")).lower() == "model"), None)


def choices(config_options: list[dict] | None) -> list[dict]:
    """[{value, name}]; grouped options are flattened."""
    out: list[dict] = []
    for c in (option(config_options) or {}).get("options") or []:
        if isinstance(c, dict) and "options" in c and "value" not in c:
            out += [x for x in c["options"] if isinstance(x, dict) and "value" in x]
        elif isinstance(c, dict) and "value" in c:
            out.append(c)
    return [{"value": str(c["value"]), "name": str(c.get("name") or c["value"])} for c in out]


def current(config_options: list[dict] | None) -> str:
    return str((option(config_options) or {}).get("currentValue") or "")


def _strip_provider(value: str) -> str:
    parts = value.split(":")
    if parts[0] == "custom" and len(parts) > 2:
        return ":".join(parts[2:])
    return ":".join(parts[1:]) if len(parts) > 1 else value


def bare(value: str, ch: list[dict] | None = None) -> str:
    """The model without its provider: what usage records. The display name knows where the
    provider ends; without one the id is split by its usual shape."""
    c = next((c for c in ch or [] if c["value"] == value), None)
    return c["name"].rsplit(SEP, 1)[-1] if c is not None else _strip_provider(value)


def _provider(c: dict) -> str:
    if SEP in c["name"]:
        return c["name"].split(SEP, 1)[0]
    parts = c["value"].split(":")
    return parts[1] if parts[0] == "custom" and len(parts) > 2 else parts[0] if len(parts) > 1 else ""


def _tail(c: dict) -> str:
    return bare(c["value"], [c]).rsplit("/", 1)[-1]


def label(value: str, ch: list[dict] | None = None) -> str:
    """The name to say or show in a sentence: the model's own name and never its id, with the
    provider only when the same model is offered through another one too."""
    if not value:
        return "its current model"
    c = next((c for c in ch or [] if c["value"] == value), None)
    if c is None:
        return bare(value).rsplit("/", 1)[-1]
    tail = _tail(c)
    if sum(1 for x in ch or [] if _tail(x) == tail) > 1 and _provider(c):
        return f"{tail} on {_provider(c)}"
    return tail


def keys(c: dict) -> list[str]:
    """What a choice can be called: for names.rank."""
    model, provider = bare(c["value"], [c]), _provider(c)
    return [_tail(c), model, c["name"], f"{_tail(c)} {provider}", c["value"]]


def match(query: str, ch: list[dict]) -> tuple[str | None, list[dict]]:
    """Spoken or typed name -> (value, []) on one clear match, else (None, what it might have been)."""
    q = str(query or "").strip()
    if not q or not ch:
        return None, []
    low = q.lower()
    for c in ch:
        if low == c["value"].lower():
            return c["value"], []
    named = [c for c in ch if low in (c["name"].lower(), bare(c["value"], [c]).lower(), _tail(c).lower())]
    if len(named) == 1:
        return named[0]["value"], []
    if named:
        return None, named
    # sure > 1: names.decide acts on a near-exact score straight away, even on a tie, and a word
    # or two of length would otherwise settle between two real models. Here only a lead counts.
    chosen, options = names.decide(names.rank(_JOINERS.sub(" ", q), ch, keys), sure=2.0)
    return (chosen["value"], []) if chosen is not None else (None, options)


def is_pick_notice(text: str) -> bool:
    t = str(text or "").strip()
    return bool(_APPLIES.match(t) or _REFUSED.match(t) or _SWITCHED.match(t)) or _NOT_SWITCHED in t


def is_refused_notice(text: str) -> bool:
    t = str(text or "").strip()
    return bool(_REFUSED.match(t)) or _NOT_SWITCHED in t
