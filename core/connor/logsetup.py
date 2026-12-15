"""Logging: rotating file in data/logs + live 'log' events to the UI Log tab."""
from __future__ import annotations

import logging
import logging.handlers
import time

from . import paths


class RedactKeys(logging.Filter):
    """No API key or auth header reaches a log, however an error came to quote one. On every handler,
    because a filter on a logger doesn't see what child loggers send."""

    def filter(self, record: logging.LogRecord) -> bool:
        from . import llm
        try:
            record.msg, record.args = llm.redact(record.getMessage()), None
            if record.exc_info and not record.exc_text:
                record.exc_text = logging.Formatter().formatException(record.exc_info)
            if record.exc_text:
                record.exc_text = llm.redact(record.exc_text)
            if record.exc_info:          # formatted above: a handler must not format the raw one again
                record.exc_info = None
        except Exception:                # a log line is never worth an exception
            pass
        return True


class HubLogHandler(logging.Handler):
    def __init__(self, hub):
        super().__init__(level=logging.INFO)
        self.hub = hub

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith(("aiohttp.access", "asyncio")):
            return
        try:
            self.hub.emit_threadsafe("log", {
                "level": record.levelname.lower(),
                "source": record.name.removeprefix("connor."),
                "text": record.getMessage() + (f"\n{record.exc_text}" if record.exc_text else ""),
                "ts": time.time(),
            })
        except Exception:
            pass


def setup_logging(hub=None) -> None:
    paths.LOGS.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    fh = logging.handlers.RotatingFileHandler(paths.LOGS / "connor.log", maxBytes=2_000_000,
                                              backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.handlers[:] = [fh, sh]
    if hub is not None:
        root.addHandler(HubLogHandler(hub))
    for handler in root.handlers:
        handler.addFilter(RedactKeys())
    for noisy in ("aiohttp.access", "httpx", "httpcore", "urllib3", "faster_whisper", "yfinance", "peewee"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
