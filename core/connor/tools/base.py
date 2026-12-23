"""Tool registry shared by every tool module.

A tool is a function the LLM can call. Register with the `@tool` decorator:

    from connor.tools.base import tool, ToolContext, ToolResult

    @tool(
        name="crypto_price",
        description="Current price of a cryptocurrency ...",
        params={
            "type": "object",
            "properties": {"symbol": {"type": "string", "description": "e.g. BTC"}},
            "required": ["symbol"],
        },
        category="info",
    )
    async def crypto_price(ctx: ToolContext, symbol: str) -> ToolResult:
        ...
        await ctx.card("price", {...})            # optional rich card (desktop + VR)
        return ToolResult.text("BTC is $64,210 (+1.2% 24h)")

Handlers may be `async def` (preferred) or plain `def` (run in a worker thread).
Handlers must never block the event loop. Dangerous actions call
`await ctx.confirm(title, detail)` and abort when it returns False.

Results go back to Claude: keep `text` compact and factual - it is the model's
only view of what happened. Use `ToolResult.image(...)` to hand pictures to the
model (vision).
"""
from __future__ import annotations

import asyncio
import base64
import inspect
import io
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable

if TYPE_CHECKING:  # pragma: no cover
    from ..core import Core

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------- result
@dataclass
class ToolResult:
    blocks: list[dict] = field(default_factory=list)   # Anthropic tool_result content blocks
    is_error: bool = False
    # It didn't work, but that can be normal (a command's non-zero exit), so it isn't shown as an error.
    # Only the agent's stuck guard reads this.
    failed: bool = False

    @classmethod
    def text(cls, text: str) -> "ToolResult":
        return cls([{"type": "text", "text": text}])

    @classmethod
    def error(cls, text: str) -> "ToolResult":
        return cls([{"type": "text", "text": text}], is_error=True)

    @classmethod
    def image(cls, image: "bytes | Path | Any", caption: str = "",
              media_type: str = "image/jpeg", max_side: int = 1568) -> "ToolResult":
        """Accepts PNG/JPEG bytes, a file path, or a PIL Image. Downscales + JPEG-encodes."""
        b64, mt = encode_image(image, max_side=max_side)
        blocks: list[dict] = [{"type": "image", "source": {"type": "base64", "media_type": mt, "data": b64}}]
        if caption:
            blocks.append({"type": "text", "text": caption})
        return cls(blocks)

    def add_text(self, text: str) -> "ToolResult":
        self.blocks.append({"type": "text", "text": text})
        return self

    def summary(self, limit: int = 160) -> str:
        for b in self.blocks:
            if b.get("type") == "text":
                t = b["text"].replace("\n", " ")
                return t[:limit] + ("…" if len(t) > limit else "")
        return "[image]"


def encode_image(image: "bytes | Path | Any", max_side: int = 1568) -> tuple[str, str]:
    from PIL import Image

    if isinstance(image, (str, Path)):
        img = Image.open(image)
    elif isinstance(image, (bytes, bytearray)):
        img = Image.open(io.BytesIO(image))
    else:
        img = image
    img = img.convert("RGB")
    if max(img.size) > max_side:
        img.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=88)
    return base64.b64encode(buf.getvalue()).decode("ascii"), "image/jpeg"


# --------------------------------------------------------------------------- context
class ToolContext:
    """What a tool handler gets. Thin facade over the Core so tools stay decoupled."""

    def __init__(self, core: "Core", turn_id: str | None = None, module: str | None = None):
        self.core = core
        self.turn_id = turn_id
        self.module = module          # owning module id of the running tool (None = core tool)

    @property
    def settings(self):
        return self.core.settings.s

    @property
    def module_settings(self):
        """Settings of the module this tool belongs to (settings.modules.<id>), or None."""
        if not self.module:
            return None
        return self.core.settings.s.modules.section(self.module)

    @property
    def http(self):
        """Shared aiohttp.ClientSession."""
        return self.core.http

    def secret(self, name: str) -> str | None:
        from .. import secrets
        return secrets.get(name)

    def service(self, name: str) -> Any:
        return self.core.services.get(name)

    async def card(self, kind: str, data: dict) -> str:
        return await self.core.hub.card(kind, data, turn_id=self.turn_id)

    async def notify(self, title: str, text: str = "", **kw) -> None:
        await self.core.hub.notify(title, text, **kw)

    async def confirm(self, title: str, detail: str = "", kind: str = "generic",
                      auto_approve_s: float | None = None, spoken: str | None = None,
                      soft_title: str | None = None, soft_spoken: str | None = None) -> bool:
        """How it asks (Ask, or go ahead after N s unless the user says no) follows `kind` and the
        user's Confirmations settings (connor/confirm_policy.py); see hub.confirm.
        auto_approve_s: the caller's own soft confirmation, whatever the setting."""
        soft = {k: v for k, v in (("soft_title", soft_title), ("soft_spoken", soft_spoken)) if v}
        return await self.core.hub.confirm(title, detail, kind, auto_approve_s=auto_approve_s, spoken=spoken, **soft)

    async def run_sync(self, fn: Callable, *a, **kw):
        return await asyncio.to_thread(fn, *a, **kw)

    def file_url(self, path: Path) -> str:
        """URL the UI / VR panel can load for a file under data/ (captures, cache)."""
        return self.core.file_url(path)


# --------------------------------------------------------------------------- registry
@dataclass
class ToolSpec:
    name: str
    description: str
    params: dict
    handler: Callable[..., Awaitable[ToolResult] | ToolResult]
    category: str = "misc"
    # hint: route turns using this tool to the smart model. "vision": it looks at an image, so
    # llm.route_to_smart decides (any choice but "never"). Category "pc": "captures_and_pc" decides.
    # True on any other tool: either choice moves it.
    smart: bool | str = False
    enabled: Callable[["Core"], bool] | None = None
    module: str | None = None    # owning module id (None = core tool); only offered while it runs
    eager: bool = False          # always sent to the model (else loaded on demand via tool search)

    def anthropic_schema(self) -> dict:
        return {"name": self.name, "description": self.description, "input_schema": self.params}


def module_of(py_module: str | None) -> str | None:
    """'connor.modules.markets.tools' -> 'markets' (tools defined inside a module package)."""
    parts = str(py_module or "").split(".")
    if len(parts) >= 3 and parts[0] == "connor" and parts[1] == "modules":
        return parts[2]
    if len(parts) >= 2 and parts[0] == "connor_user_modules":      # user modules (Connor/modules/<id>/)
        return parts[1]
    return None


def module_running(core: "Core", module_id: str) -> bool:
    """Is the module running? Cores without a module manager (unit-test fakes) allow everything."""
    mm = getattr(core, "modules", None)
    if mm is None:
        return True
    try:
        return bool(mm.is_running(module_id))
    except Exception:
        return False


class Registry:
    def __init__(self) -> None:
        self.tools: dict[str, ToolSpec] = {}

    def add(self, spec: ToolSpec) -> None:
        if spec.name in self.tools:
            log.warning("tool %s re-registered", spec.name)
        self.tools[spec.name] = spec

    def remove(self, name: str) -> ToolSpec | None:
        return self.tools.pop(name, None)

    def of_module(self, module_id: str) -> list[ToolSpec]:
        return [t for t in self.tools.values() if t.module == module_id]

    def available(self, core: "Core") -> list[ToolSpec]:
        out = []
        for t in self.tools.values():
            try:
                if t.module and not module_running(core, t.module):
                    continue
                if t.enabled is None or t.enabled(core):
                    out.append(t)
            except Exception:
                log.exception("enabled() failed for tool %s", t.name)
        return out

    async def call(self, core: "Core", name: str, args: dict, turn_id: str | None = None) -> ToolResult:
        spec = self.tools.get(name)
        if spec is None:
            return ToolResult.error(f"Unknown tool {name}")
        if spec.module and not module_running(core, spec.module):
            return ToolResult.error(f"{name} belongs to the '{spec.module}' module, which is turned off "
                                    "(Modules tab).")
        ctx = ToolContext(core, turn_id, module=spec.module)
        try:
            if inspect.iscoroutinefunction(spec.handler):
                res = await spec.handler(ctx, **args)
            else:
                res = await asyncio.to_thread(spec.handler, ctx, **args)
            if isinstance(res, str):
                res = ToolResult.text(res)
            if not isinstance(res, ToolResult):
                res = ToolResult.text(str(res))
            return res
        except TypeError as e:
            log.warning("bad args for %s: %s", name, e)
            return ToolResult.error(f"Bad arguments for {name}: {e}")
        except Exception as e:
            log.exception("tool %s failed", name)
            return ToolResult.error(f"{name} failed: {type(e).__name__}: {e}")


registry = Registry()


def tool(name: str, description: str, params: dict | None = None, *, category: str = "misc",
         smart: bool | str = False, enabled: Callable[["Core"], bool] | None = None,
         eager: bool = False, module: str | None = None):
    """Register a tool. Tools defined inside a module package (connor.modules.<id>.*) belong to
    that module automatically (pass module= for others). eager=True: always sent to the model
    (everyday, latency-sensitive tools); otherwise it's found on demand via tool search."""
    params = params or {"type": "object", "properties": {}}

    def deco(fn):
        owner = module or module_of(getattr(fn, "__module__", None))
        registry.add(ToolSpec(name, description.strip(), params, fn, category, smart, enabled,
                              module=owner, eager=eager))
        return fn
    return deco
