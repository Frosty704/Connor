"""Agent Client Protocol (ACP) client connection: JSON-RPC 2.0 in both directions over an agent's
stdin/stdout (https://agentclientprotocol.com, protocol version 1). Shared plumbing: the
coding_agent and hermes modules both use it.

    conn = ACPConnection(argv, env=env, cwd=project, label="agent",
                         on_notification=handle_update,      # (method, params) - session/update ...
                         on_request=handle_request,          # async (method, params) -> result
                         on_exit=handle_exit)                # (code, reason) - the agent died
    init = await conn.start()                                 # spawn + initialize
    new = await conn.request("session/new", {"cwd": project, "mcpServers": []})
    res = await conn.request("session/prompt", {...}, timeout=None)   # -> {"stopReason": ...}
    await conn.notify("session/cancel", {"sessionId": ...})
    await conn.close()

The process is a connor.stdio_proc.StdioProcess (hidden, kill-on-close job object, redacted
rate-limited stderr). Connor advertises no client file-system or terminal capabilities: the agent
works on the project with its own tools and asks Connor only for permissions. Agent -> client
requests other than the ones `on_request` handles get JSON-RPC "method not found".
"""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
from typing import Any, Awaitable, Callable

from .stdio_proc import ProcessGone, StdioProcess

log = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
AUTH_REQUIRED = -32000
METHOD_NOT_FOUND = -32601
INIT_TIMEOUT_S = 60.0
REQUEST_TIMEOUT_S = 60.0
CLIENT_INFO = {"name": "connor", "title": "Connor", "version": "1.0"}
# no fs/*, no terminal/*, no terminal login; questions to the user as forms (elicitation, form mode
# only - URL mode would send the user to web pages the agent picks)
CLIENT_CAPABILITIES = {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False,
                       "elicitation": {"form": {}}}
INVALID_PARAMS = -32602


class ACPError(Exception):
    def __init__(self, message: str, code: int | None = None, data: Any = None):
        super().__init__(message)
        self.code = code
        self.data = data

    @property
    def auth_required(self) -> bool:
        return self.code == AUTH_REQUIRED


class AgentGone(ACPError):
    """The agent process isn't running (never started, crashed or was stopped)."""


class ACPConnection:
    def __init__(self, argv: list[str], *, env: dict[str, str] | None = None, cwd: str | None = None,
                 label: str = "agent", redact_values: list[str] | None = None,
                 on_notification: Callable[[str, dict], Any] | None = None,
                 on_request: Callable[[str, dict], Awaitable[Any]] | None = None,
                 on_exit: Callable[[int | None, str], Any] | None = None) -> None:
        self.label = label
        self.proc = StdioProcess(argv, env=env, cwd=cwd, label=label, redact_values=redact_values, logger=log)
        self.on_notification = on_notification
        self.on_request = on_request
        self.on_exit = on_exit
        self._ids = itertools.count(1)
        self._pending: dict[Any, asyncio.Future] = {}
        self._tasks: set[asyncio.Task] = set()
        self.init: dict = {}
        self.closed = False

    # ------------------------------------------------------------------ info
    @property
    def alive(self) -> bool:
        return self.proc.alive and not self.closed

    @property
    def agent_info(self) -> dict:
        return dict(self.init.get("agentInfo") or {})

    @property
    def capabilities(self) -> dict:
        return dict(self.init.get("agentCapabilities") or {})

    @property
    def auth_methods(self) -> list[dict]:
        return [m for m in (self.init.get("authMethods") or []) if isinstance(m, dict)]

    @property
    def stderr_tail(self):
        return self.proc.stderr_tail

    # ------------------------------------------------------------------ lifecycle
    async def start(self, timeout: float = INIT_TIMEOUT_S) -> dict:
        """Start the agent and run `initialize`. Raises AgentGone / ACPError."""
        try:
            await self.proc.start(on_message=self._on_line, on_exit=self._exited)
        except (OSError, ValueError) as e:
            raise AgentGone(f"couldn't start {self.label}: {e}") from None
        try:
            res = await self.request("initialize", {"protocolVersion": PROTOCOL_VERSION,
                                                    "clientCapabilities": CLIENT_CAPABILITIES,
                                                    "clientInfo": CLIENT_INFO}, timeout)
        except BaseException:
            await self.close()
            raise
        self.init = res if isinstance(res, dict) else {}
        version = self.init.get("protocolVersion")
        if version != PROTOCOL_VERSION:
            await self.close()
            raise ACPError(f"{self.label} speaks ACP version {version}, Connor speaks {PROTOCOL_VERSION}")
        return self.init

    async def close(self, grace: float = 3.0) -> None:
        if self.closed:
            return
        self.closed = True
        for t in list(self._tasks):
            t.cancel()
        try:
            await self.proc.stop(grace)
        finally:
            self._fail_pending(AgentGone(f"{self.label} stopped"))

    def _exited(self, code: int | None, reason: str) -> None:
        self._fail_pending(AgentGone(reason))
        if self.on_exit is not None and not self.closed:
            try:
                r = self.on_exit(code, reason)
                if asyncio.iscoroutine(r):
                    asyncio.get_running_loop().create_task(r)
            except Exception:
                log.exception("%s on_exit failed", self.label)

    def _fail_pending(self, exc: Exception) -> None:
        pending, self._pending = self._pending, {}
        for fut in pending.values():
            if not fut.done():
                fut.set_exception(exc)

    # ------------------------------------------------------------------ outgoing
    async def _send(self, msg: dict) -> None:
        try:
            await self.proc.send((json.dumps(msg, ensure_ascii=True) + "\n").encode("ascii"))
        except ProcessGone as e:
            raise AgentGone(str(e)) from None

    async def request(self, method: str, params: dict | None = None,
                      timeout: float | None = REQUEST_TIMEOUT_S) -> Any:
        """One request -> its result. timeout=None waits as long as it takes (session/prompt)."""
        if self.closed:
            raise AgentGone(f"{self.label} stopped")
        rid = next(self._ids)
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            await self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
            msg = await (asyncio.wait_for(asyncio.shield(fut), timeout) if timeout else fut)
        except asyncio.TimeoutError:
            raise ACPError(f"{method}: no answer from {self.label} within {timeout:g} s") from None
        finally:
            self._pending.pop(rid, None)
        if "error" in msg:
            err = msg.get("error") or {}
            raise ACPError(str(err.get("message") or "error"), code=err.get("code"), data=err.get("data"))
        return msg.get("result")

    async def notify(self, method: str, params: dict | None = None) -> None:
        await self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    # ------------------------------------------------------------------ incoming
    async def _on_line(self, line: bytes) -> None:
        try:
            msg = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            log.debug("%s: non-JSON line ignored: %.80r", self.label, line)
            return
        for m in msg if isinstance(msg, list) else [msg]:
            if not isinstance(m, dict):
                continue
            if "method" not in m and "id" in m:                          # a response to us
                fut = self._pending.get(m["id"])
                if fut is not None and not fut.done():
                    fut.set_result(m)
            elif "method" in m and "id" in m:                            # agent -> client request
                t = asyncio.get_running_loop().create_task(self._answer(m))
                self._tasks.add(t)
                t.add_done_callback(self._tasks.discard)
            elif "method" in m and self.on_notification is not None:     # notification
                try:
                    r = self.on_notification(str(m["method"]), m.get("params") or {})
                    if asyncio.iscoroutine(r):
                        await r
                except Exception:
                    log.exception("%s: handling %s failed", self.label, m.get("method"))

    async def _answer(self, m: dict) -> None:
        rid, method = m.get("id"), str(m.get("method"))
        try:
            if self.on_request is None:
                raise ACPError("method not found", METHOD_NOT_FOUND)
            result = await self.on_request(method, m.get("params") or {})
            reply = {"jsonrpc": "2.0", "id": rid, "result": result if result is not None else {}}
        except ACPError as e:
            reply = {"jsonrpc": "2.0", "id": rid, "error": {"code": e.code or -32603, "message": str(e)}}
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.exception("%s: answering %s failed", self.label, method)
            reply = {"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": f"{type(e).__name__}"}}
        try:
            await self._send(reply)
        except AgentGone:
            pass
