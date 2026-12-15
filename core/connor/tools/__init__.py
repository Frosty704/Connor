"""Tool packages. `load_all()` imports every module under connor.tools.* so their
@tool decorators register. A module that fails to import is logged and skipped,
so one broken integration never takes the assistant down."""
from __future__ import annotations

import importlib
import logging
import pkgutil

from .base import ToolContext, ToolResult, registry, tool  # noqa: F401

log = logging.getLogger(__name__)

_loaded = False
failed: dict[str, str] = {}


def load_all() -> None:
    global _loaded
    if _loaded:
        return
    _loaded = True
    pkg = importlib.import_module(__name__)
    for mod in pkgutil.walk_packages(pkg.__path__, prefix=__name__ + "."):
        if mod.name.endswith(".base") or ".tests" in mod.name or mod.name.split(".")[-1].startswith("_"):
            continue
        try:
            importlib.import_module(mod.name)
        except Exception as e:
            failed[mod.name] = f"{type(e).__name__}: {e}"
            log.exception("tool module %s failed to import", mod.name)
