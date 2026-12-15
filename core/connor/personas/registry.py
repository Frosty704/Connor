"""What a module adds to the profile system. The core never imports a module, so the Discord module
registers here while it runs and removes itself when it stops.

  examples provider  the owner's message corpus lives in the Discord module; with the module off,
                     retrieval for `me` returns nothing and the card alone is used
  sampler            a sample reply on a surface other than Connor ("Try it"). It never sends.
"""
from __future__ import annotations

from typing import Any, Awaitable, Callable

ExamplesFn = Callable[[str, int, int], list[str]]            # (query, k, anchors) -> lines
SamplerFn = Callable[[str, str], Awaitable[dict]]            # (text, profile id) -> reply

_examples: dict[str, ExamplesFn] = {}
_samplers: dict[str, SamplerFn] = {}


def set_examples(pid: str, fn: ExamplesFn | None) -> None:
    if fn is None:
        _examples.pop(pid, None)
    else:
        _examples[pid] = fn


def examples_for(pid: str) -> ExamplesFn | None:
    return _examples.get(pid)


def set_sampler(surface: str, fn: SamplerFn | None) -> None:
    if fn is None:
        _samplers.pop(surface, None)
    else:
        _samplers[surface] = fn


def sampler_for(surface: str) -> Any:
    return _samplers.get(surface)
