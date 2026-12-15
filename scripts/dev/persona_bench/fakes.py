"""Stand-in model clients. They return replies written in code, never from a model, so a run with them costs nothing
and can't reach the network. Used by the tests and by `--fake`.

A client has the shape the reply path calls: `await client.messages.create(**kw)` returning an object with
`content` (text blocks), `usage` (None) and `stop_reason`.
"""
from __future__ import annotations

import json
import random
from types import SimpleNamespace as NS
from typing import Callable

from . import dataset as ds_mod


def reply_json(messages: list[str]) -> str:
    return json.dumps({"messages": list(messages), "confidence": 0.9, "escalate": False, "safety": False, "reason": "fake"})


class FakeModel:
    """Answers every request with `fn()`'s messages. `calls` counts the requests."""

    def __init__(self, fn: Callable[[], list[str]]):
        self.fn = fn
        self.messages = self
        self.calls = 0

    async def create(self, **kw):
        self.calls += 1
        return NS(content=[NS(type="text", text=reply_json(self.fn()))], usage=None, stop_reason="end_turn")


class Forbidden:
    """A client that fails the test the moment it is used: for passes that must make no model call."""

    def __init__(self):
        self.messages = self
        self.calls = 0

    async def create(self, **kw):
        self.calls += 1
        raise AssertionError("a model client was called where none may be")


# What each fake style says. `lines(case, pool, rng)` -> the messages of the reply.
def _owner_like(case, pool, rng):            # a random real reply of the owner from before the cut: close to the truth in style
    return list(rng.choice(pool)) if pool else ["ok"]


def _truth(case, pool, rng):                 # the held-out reply itself: only for tests of the scoring (the best possible)
    return list(case.reference)


def _bland(case, pool, rng):                 # a polite assistant: long, capitalised, punctuated
    return ["Sure, I would be happy to help with that. Please let me know if there is anything else you need."]


def _shouty(case, pool, rng):                # capitals and exclamation marks, three messages
    return ["THAT IS GREAT!", "I CANNOT WAIT!!!", "Absolutely, let us do it!"]


def _repeating(case, pool, rng):             # the same opener and closer every time (the echo problem)
    return ["Dude. " + (list(rng.choice(pool))[0] if pool else "ok") + " \U0001F602"]


FAKE_STYLES: dict[str, Callable] = {"owner_like": _owner_like, "truth": _truth, "bland": _bland, "shouty": _shouty,
                                    "repeating": _repeating}


def style_client(style: str, case: ds_mod.Case, pool: list[list[str]], seed: int = 1) -> FakeModel:
    fn = FAKE_STYLES[style]
    rng = random.Random(f"{seed}:{style}:{case.id}")
    return FakeModel(lambda: fn(case, pool, rng))


class FakeJudge:
    """A judge that picks A or B at random (so it is right about half the time): the optional judge's plumbing."""

    def __init__(self, seed: int = 1):
        self.rng = random.Random(seed)
        self.messages = self
        self.calls = 0

    async def create(self, **kw):
        self.calls += 1
        return NS(content=[NS(type="text", text=json.dumps({"real": self.rng.choice("AB"), "confidence": 0.5, "reason": "fake"}))],
                  usage=None, stop_reason="end_turn")
