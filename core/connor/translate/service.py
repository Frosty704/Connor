"""Service "translate": the shared translators, so any feature can use one without knowing the others.

    tr = core.services["translate"].lease("gemma")   # or "translategemma", "llm" (Connor's fast model)
    tr.load()                                         # blocking, from a worker thread
    tr.translate("line", "ja", "en")                  # blocking -> Translation
    tr.close()                                        # this user is done

Backends are shared, so two features use one process. A lease takes its place at load(); when the
last one closes, the process ends and its GPU memory is free. A process nobody has used for
IDLE_RELEASE_S also ends and comes back with the next line, which then waits for it to load. The two
local models share one slot (llama.py): only one process runs, and loading one ends the other, which
comes back the same way with its next line.

Hub commands: translate.status, translate.install. Events: translate.status, translate.install.
"""
from __future__ import annotations

import asyncio
import logging
import threading

from . import install
from .base import Checked, Support, Translation, Translator, TranslatorError
from .gemma import GemmaTranslator
from .llama import Slot
from .. import llm as core_llm
from .llm import LlmTranslator
from .translategemma import TranslateGemmaTranslator

log = logging.getLogger(__name__)

IDLE_RELEASE_S = 300.0
SWEEP_EVERY_S = 15.0
LOCAL = {"gemma": GemmaTranslator, "translategemma": TranslateGemmaTranslator}
ENGINES = (*LOCAL, "llm")


class Lease:
    """A Translator tied to one user of a shared backend."""

    def __init__(self, svc: "TranslateService", engine: str) -> None:
        self._svc, self._engine = svc, engine
        self._held = False

    @property
    def _tr(self) -> Translator:
        return self._svc.backend(self._engine)

    @property
    def id(self) -> str:
        return self._tr.id

    @property
    def needs_gpu(self) -> bool:
        return self._tr.needs_gpu

    def supports(self, src: str, tgt: str) -> Support:
        return self._tr.supports(src, tgt)

    def ready(self) -> tuple[bool, str]:
        return self._tr.ready()

    def load(self) -> None:
        self._held = True
        self._svc._hold(self._engine, self)
        self._tr.load()

    def translate(self, text: str, src: str, tgt: str, glossary: dict[str, str] | None = None) -> Translation:
        return self._tr.translate(text, src, tgt, glossary)

    def close(self) -> None:
        if self._held:
            self._held = False
            self._svc._drop(self._engine, self)


class TranslateService:
    name = "translate"

    def __init__(self, core) -> None:
        self.core = core
        self.hub = core.hub
        self._lock = threading.Lock()
        self._backends: dict[str, Translator] = {}
        self._users: dict[str, set] = {e: set() for e in ENGINES}
        self._slot = Slot()
        self._installing: asyncio.Task | None = None
        self._installing_model = ""
        self._sweeper: asyncio.Task | None = None

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        @self.hub.command("translate.status")
        def _status(data, client):
            return self.status()

        @self.hub.command("translate.install")
        async def _install(data, client):
            return await self.install((data or {}).get("model") or "gemma")

        self._sweeper = asyncio.get_running_loop().create_task(self._sweep_loop(), name="translate-sweep")

    async def stop(self) -> None:
        if self._sweeper is not None:
            self._sweeper.cancel()
        self.hub.handlers.pop("translate.status", None)
        self.hub.handlers.pop("translate.install", None)
        for e in ENGINES:
            self._users[e].clear()
        await asyncio.gather(*(asyncio.to_thread(tr.close) for tr in list(self._backends.values())),
                             return_exceptions=True)

    # ------------------------------------------------------------------ translators
    def _make(self, engine: str) -> Translator:
        if engine in LOCAL:
            return Checked(LOCAL[engine](slot=self._slot))
        if engine == "llm":
            return Checked(LlmTranslator(lambda: core_llm.fast(self.core.settings.s), self.hub.run_coro_threadsafe))
        raise ValueError(f"unknown translator {engine!r}")

    def backend(self, engine: str) -> Translator:
        with self._lock:
            tr = self._backends.get(engine)
            if tr is None:
                tr = self._backends[engine] = self._make(engine)
            return tr

    def lease(self, engine: str) -> Lease:
        """A shared translator for one user. Holds nothing until load()."""
        if engine not in ENGINES:
            raise ValueError(f"unknown translator {engine!r}")
        return Lease(self, engine)

    def _hold(self, engine: str, lease: Lease) -> None:
        with self._lock:
            self._users[engine].add(lease)

    def _drop(self, engine: str, lease: Lease) -> None:
        with self._lock:
            self._users[engine].discard(lease)
            last = not self._users[engine]
            tr = self._backends.get(engine)
        if last and tr is not None:
            tr.close()

    def ready(self, engine: str) -> tuple[bool, str]:
        return self.backend(engine).ready()

    def supports(self, engine: str, src: str, tgt: str) -> Support:
        return self.backend(engine).supports(src, tgt)

    def release_idle(self, idle_s: float = IDLE_RELEASE_S) -> None:
        """End a backend process nobody used for a while. Its users keep their leases."""
        for tr in list(self._backends.values()):
            if tr.idle_s() >= idle_s:
                log.info("%s unused for %.0f s - releasing it", tr.id, idle_s)
                tr.close()

    def model_holders(self) -> list:
        """The local models that are up, for resources.py. Unloading ends the process as the idle sweep does
        (release_idle): its users keep their leases and the next line starts it again."""
        from ..resources import Holder
        out = []
        for engine in LOCAL:
            tr = self._backends.get(engine)
            if tr is None or not tr.running:
                continue
            out.append(Holder(
                id=f"translate_{engine}", name=f"{install.MODELS[engine].name} translator",
                where=lambda tr=tr: "gpu" if tr.needs_gpu else "cpu", loaded=lambda tr=tr: tr.running,
                unload=lambda tr=tr: asyncio.to_thread(tr.close), busy=lambda tr=tr: tr.busy, pid=lambda tr=tr: tr.pid,
                busy_text="It is translating a line right now. Try again in a moment."))
        return out

    async def _sweep_loop(self) -> None:
        while True:
            await asyncio.sleep(SWEEP_EVERY_S)
            try:
                await asyncio.to_thread(self.release_idle)
            except Exception:
                log.exception("releasing idle translators failed")

    # ------------------------------------------------------------------ status + install
    def _local_status(self, engine: str) -> dict:
        m, tr = install.MODELS[engine], self._backends.get(engine)
        return {"name": m.name, "installed": install.installed(engine),
                "installing": self._busy() and self._installing_model == engine,
                "running": bool(tr is not None and tr.running), "disk_gb": m.disk_gb, "gpu_gb": m.gpu_gb}

    def status(self) -> dict:
        ok, why = self.ready("llm")
        return {**{e: self._local_status(e) for e in LOCAL},
                "llm": {"ready": ok, "reason": why, "model": self.core.settings.s.llm.fast_model}}

    def _busy(self) -> bool:
        return self._installing is not None and not self._installing.done()

    async def install(self, model: str = "gemma") -> dict:
        """Fetch one local model in the background: `translate.install` events
        {model, stage, percent, message}, then `translate.status`. One install at a time."""
        if model not in LOCAL:
            return {"ok": False, "error": f"unknown translator {model!r}"}
        if self._busy():
            return {"ok": True, "started": False, "running": True, "model": self._installing_model}

        def progress(d: dict) -> None:
            self.hub.emit_threadsafe("translate.install", {**d, "model": model})

        async def run() -> None:
            try:
                r = await asyncio.to_thread(install.install, model, progress=progress)
                log.info("local translator %s installed: %s", model, r)
            except Exception as e:  # noqa: BLE001 - shown in the UI
                log.exception("installing the local translator failed")
                progress({"stage": "error", "percent": 0, "message": str(e)})
            self._installing = None
            await self.hub.emit("translate.status", self.status())

        self._installing_model = model
        self._installing = asyncio.get_running_loop().create_task(run(), name="translate-install")
        return {"ok": True, "started": True, "running": True, "model": model}


def create(core) -> TranslateService:
    return TranslateService(core)


__all__ = ["ENGINES", "IDLE_RELEASE_S", "Lease", "TranslateService", "TranslatorError", "create"]
