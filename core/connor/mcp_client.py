"""Minimal async MCP client (Model Context Protocol) on aiohttp. Generic and reusable.

Transports:

* **Legacy HTTP+SSE** (protocol 2024-11-05, used by many desktop-app plugins): `GET <url>` opens an
  SSE stream whose first event is `endpoint` (data = a relative POST URL with a session id).
  Requests are POSTed there as JSON-RPC (the server answers `202 Accepted`); responses arrive
  as SSE `message` events and are matched to their request by id.
* **Streamable HTTP** (2025-03-26+), used automatically when `GET <url>` answers 405/406
  (or always with transport="http"): each request is POSTed to `<url>` and answered with JSON
  or a short SSE stream; `Mcp-Session-Id` is kept across requests.
* **stdio** (transport="stdio"): Connor starts the server program itself (`command` = argv,
  already resolved - see connor/winproc.py resolve_command) hidden and inside a kill-on-close
  job object, and speaks newline-delimited JSON-RPC over its stdin/stdout. stderr goes to a
  rate-limited debug log with anything token-like (and the given secret values) redacted.
  Closing the client stops the process cleanly: stdin closed -> wait -> terminate -> kill,
  then the job is closed (which ends anything the server started). An unexpected exit fails
  the pending requests and calls `on_exit(code, reason)`.

Used by the mcp_servers module (servers the user adds, and integrations such as the music
player's; extra `headers` carry an HTTP server's auth token).

    client = MCPClient("http://localhost:8808/mcp")
    res = await client.call_tool("get_forecast", {"city": "Springfield"})   # -> ToolCallResult
    print(res.text)
    await client.close()

    client = MCPClient(transport="stdio", command=["C:/.../node.exe", "C:/.../server.js"],
                       env={...}, cwd="C:/...")

`call_tool` connects lazily, and after a dropped stream it reconnects on the next call. A
request that may already have reached the server is never re-sent (tools are not idempotent);
only a POST that failed to connect, or that the server rejected because the session was
gone, is retried once on a fresh connection.

Errors: `MCPNotRunning` (server unreachable / connection lost), `MCPTimeout`,
`MCPToolError` (JSON-RPC error or a result with `isError`), `MCPProtocolError` (it's not an
MCP server, or it broke the protocol). All derive from `MCPError`.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin

import aiohttp

log = logging.getLogger(__name__)

PROTOCOL_VERSION = "2024-11-05"
MAX_STDIO_MESSAGE = 32 * 1024 * 1024        # one JSON-RPC line from a stdio server
STOP_GRACE_S = 3.0                           # stdio: after closing stdin, before terminate()


# --------------------------------------------------------------------------- redaction
from . import __version__  # noqa: E402
from .stdio_proc import ProcessGone, StdioProcess, redact  # noqa: E402,F401  (redact re-exported)


# --------------------------------------------------------------------------- errors
class MCPError(Exception):
    """Base class for every MCP client failure."""


class MCPNotRunning(MCPError):
    """The server can't be reached (refused / no such host) or the connection was lost."""


class MCPTimeout(MCPError):
    """No answer in time."""


class MCPProtocolError(MCPError):
    """Something answered, but not like an MCP server."""


class MCPConfigError(MCPProtocolError):
    """The server answered, and what it said can't change by itself: it refused the credentials, or
    the address is the wrong kind of endpoint. Retrying is pointless until the owner changes
    something (the service doesn't retry a failed connect with this)."""


class MCPToolError(MCPError):
    """The server reported an error: a JSON-RPC error, or a tool result with isError."""

    def __init__(self, message: str, *, code: int | None = None, content: list | None = None):
        super().__init__(message)
        self.code = code
        self.content = content or []


class _Undelivered(Exception):
    """The request certainly did not reach the server (safe to retry on a new connection)."""


def _origin(url: str) -> tuple[str, str, int | None]:
    from urllib.parse import urlsplit
    u = urlsplit(url)
    port = u.port or {"http": 80, "https": 443}.get(u.scheme)
    return (u.scheme, (u.hostname or "").lower(), port)


# --------------------------------------------------------------------------- results
@dataclass
class ToolCallResult:
    content: list[dict] = field(default_factory=list)
    is_error: bool = False

    @property
    def text(self) -> str:
        return "\n".join(str(b.get("text", "")) for b in self.content
                         if isinstance(b, dict) and b.get("type") == "text")


def text_of(result: dict | None) -> str:
    return "\n".join(str(b.get("text", "")) for b in (result or {}).get("content") or []
                     if isinstance(b, dict) and b.get("type") == "text")


# --------------------------------------------------------------------------- SSE parsing
class SSEParser:
    """Incremental text/event-stream parser that copes with very long data lines (a large
    tool result is one line; aiohttp's own line reader gives up at ~128 KB)."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._scan = 0
        self._event = ""
        self._data: list[str] = []

    def feed(self, chunk: bytes) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        self._buf += chunk
        while True:
            i = self._buf.find(b"\n", self._scan)
            if i < 0:
                self._scan = len(self._buf)
                break
            raw = bytes(self._buf[:i])
            del self._buf[:i + 1]
            self._scan = 0
            line = raw.rstrip(b"\r").decode("utf-8", "replace")
            if not line:
                if self._data:
                    out.append((self._event or "message", "\n".join(self._data)))
                self._event, self._data = "", []
                continue
            if line.startswith(":"):
                continue                       # comment / keep-alive
            name, _, value = line.partition(":")
            if value.startswith(" "):
                value = value[1:]
            if name == "event":
                self._event = value
            elif name == "data":
                self._data.append(value)
        return out


# --------------------------------------------------------------------------- client
TRANSPORTS = ("auto", "sse", "http", "stdio")


class MCPClient:
    """transport: "auto" (GET first: an SSE stream = legacy, 405/406 = streamable HTTP),
    "sse" (legacy HTTP+SSE only), "http" (streamable HTTP only, no GET probe) or "stdio"
    (start `command` and talk over its stdin/stdout).
    headers: extra request headers (e.g. Authorization) sent with every request - never logged.
    A legacy server's `endpoint` must be on the same origin as `url` (no redirects elsewhere).
    stdio: `command` (argv), `env` (the child's whole environment), `cwd`, `label` (for logs),
    `redact_values` (secret values scrubbed from logged stderr), `on_exit(code, reason)`."""

    def __init__(self, url: str = "", *, client_name: str = "connor", client_version: str = __version__,
                 connect_timeout: float = 4.0, init_timeout: float = 10.0,
                 post_timeout: float = 15.0, transport: str = "auto",
                 headers: dict[str, str] | None = None,
                 command: list[str] | None = None, env: dict[str, str] | None = None,
                 cwd: str | None = None, label: str = "", redact_values: list[str] | None = None,
                 on_exit: Callable[[int | None, str], Any] | None = None,
                 max_message_bytes: int = MAX_STDIO_MESSAGE) -> None:
        if transport not in TRANSPORTS:
            raise ValueError(f"transport must be one of {TRANSPORTS}")
        if transport == "stdio" and not command:
            raise ValueError("stdio transport needs a command")
        self.url = url
        self.transport = transport
        self.headers = dict(headers or {})
        self.command = list(command or [])
        self.env = env
        self.cwd = cwd
        self.label = label or (Path(self.command[0]).stem if self.command else url)
        self.redact_values = [v for v in (redact_values or []) if v]
        self.on_exit = on_exit
        self.max_message_bytes = max_message_bytes
        self._sp: StdioProcess | None = None
        self._last_sp: StdioProcess | None = None
        self.client_info = {"name": client_name, "version": client_version}
        self.connect_timeout = connect_timeout
        self.init_timeout = init_timeout
        self.post_timeout = post_timeout
        self.mode: str | None = None              # "sse" | "http" once connected
        self.server_info: dict = {}
        self.instructions = ""
        self.protocol_version: str | None = None
        self._session: aiohttp.ClientSession | None = None
        self._resp: aiohttp.ClientResponse | None = None
        self._reader: asyncio.Task | None = None
        self._post_url: str | None = None
        self._http_session_id: str | None = None
        self._pending: dict[Any, asyncio.Future] = {}
        self._ids = itertools.count(1)
        self._lock = asyncio.Lock()
        self._ready = False
        self.last_error: str | None = None

    # ------------------------------------------------------------------ state
    @property
    def connected(self) -> bool:
        if not self._ready:
            return False
        if self.mode == "sse":
            return self._reader is not None and not self._reader.done()
        if self.mode == "stdio":
            return self._sp is not None and self._sp.alive
        return self.mode == "http"

    async def connect(self) -> None:
        """Open + initialize if not connected. Raises MCPNotRunning / MCPProtocolError / MCPTimeout."""
        if self.connected:
            return
        async with self._lock:
            if self.connected:
                return
            try:
                await self._open()
            except BaseException as e:
                self.last_error = f"{type(e).__name__}: {e}"
                await self._teardown(MCPNotRunning("connection closed"))
                raise

    async def close(self) -> None:
        async with self._lock:
            await self._teardown(MCPNotRunning("client closed"))

    async def __aenter__(self) -> "MCPClient":
        await self.connect()
        return self

    async def __aexit__(self, *a) -> None:
        await self.close()

    # ------------------------------------------------------------------ public calls
    async def call_tool(self, name: str, arguments: dict | None = None, timeout: float = 15.0) -> ToolCallResult:
        result = await self.request("tools/call", {"name": name, "arguments": arguments or {}}, timeout)
        res = ToolCallResult(content=list(result.get("content") or []), is_error=bool(result.get("isError")))
        if res.is_error:
            raise MCPToolError(res.text or f"{name} failed", content=res.content)
        return res

    async def list_tools(self, timeout: float = 15.0) -> list[dict]:
        tools: list[dict] = []
        cursor = None
        for _ in range(50):
            params = {"cursor": cursor} if cursor else {}
            result = await self.request("tools/list", params, timeout)
            tools += list(result.get("tools") or [])
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return tools

    async def request(self, method: str, params: dict | None = None, timeout: float = 15.0) -> dict:
        """One JSON-RPC request (connects first). Retries once on a fresh connection only if the
        request provably never reached the server."""
        for attempt in (0, 1):
            await self.connect()
            try:
                return await self._request(method, params or {}, timeout)
            except _Undelivered as e:
                log.info("mcp %s: %s - reconnecting", method, e)
                async with self._lock:
                    await self._teardown(MCPNotRunning("reconnecting"))
                if attempt:
                    raise MCPNotRunning(f"MCP server unreachable ({e})") from None
        raise MCPNotRunning("MCP server unreachable")      # pragma: no cover

    # ------------------------------------------------------------------ connection
    async def _open(self) -> None:
        await self._teardown(MCPNotRunning("reconnecting"))
        if self.transport == "stdio":
            await self._open_stdio()
            try:
                await self._initialize()
            except _Undelivered as e:
                raise MCPNotRunning(f"{self.label} stopped right after starting{self._why()} ({e})") from None
            return
        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=self.connect_timeout))
        if self.transport == "http":
            self.mode = "http"                     # streamable HTTP only: no standalone GET stream
            self._post_url = self.url
            try:
                await self._initialize()
            except _Undelivered as e:
                raise MCPNotRunning(f"can't reach {self.url}: {e}") from None
            return
        try:
            resp = await asyncio.wait_for(
                self._session.get(self.url, headers={**self.headers, "Accept": "text/event-stream"}),
                self.connect_timeout + 2)
        except (aiohttp.ClientConnectionError, OSError, asyncio.TimeoutError) as e:
            raise MCPNotRunning(f"can't reach {self.url}: {type(e).__name__}: {e}") from None
        except aiohttp.ClientError as e:
            raise MCPProtocolError(f"{type(e).__name__}: {e}") from None
        ctype = resp.headers.get("Content-Type", "").lower()
        if resp.status == 200 and "text/event-stream" in ctype:
            self.mode = "sse"
            self._resp = resp
            endpoint: asyncio.Future = asyncio.get_running_loop().create_future()
            self._reader = asyncio.create_task(self._read_stream(resp, endpoint), name="mcp-sse-reader")
            try:
                ep = await asyncio.wait_for(asyncio.shield(endpoint), self.init_timeout)
            except asyncio.TimeoutError:
                raise MCPProtocolError("the server sent no endpoint event") from None
            post_url = urljoin(self.url, ep.strip())
            if _origin(post_url) != _origin(self.url):
                raise MCPConfigError("the server's endpoint is on another host - refused")
            self._post_url = post_url
        elif resp.status in (405, 406) and self.transport == "sse":
            resp.release()
            raise MCPConfigError(f"HTTP {resp.status}: {self.url} is not a legacy SSE endpoint "
                                 "(try the streamable HTTP transport)")
        elif resp.status in (405, 406):
            resp.release()
            self.mode = "http"                     # streamable HTTP: no standalone GET stream
            self._post_url = self.url
        else:
            body = ""
            try:
                body = (await resp.text())[:120]
            except Exception:
                pass
            resp.release()
            if resp.status in (401, 403):
                raise MCPConfigError(f"HTTP {resp.status}: the server refused the credentials")
            raise MCPProtocolError(f"HTTP {resp.status} ({ctype or 'no content type'}) from {self.url}"
                                   + (f": {body}" if body else ""))
        await self._initialize()

    async def _initialize(self) -> None:
        result = await self._request("initialize", {
            "protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": self.client_info},
            self.init_timeout)
        self.server_info = dict(result.get("serverInfo") or {})
        self.instructions = str(result.get("instructions") or "")[:4000]    # the server's own usage notes
        self.protocol_version = result.get("protocolVersion")
        await self._notify("notifications/initialized")
        self._ready = True
        self.last_error = None
        log.info("mcp connected to %s (%s, %s %s)", self.url or self.label, self.mode,
                 self.server_info.get("name"), self.server_info.get("version"))

    # ------------------------------------------------------------------ stdio transport
    @property
    def pid(self) -> int | None:
        sp = self._sp or self._last_sp
        return sp.pid if sp is not None else None

    @property
    def exit_code(self) -> int | None:
        sp = self._sp or self._last_sp
        return sp.exit_code if sp is not None else None

    @property
    def stderr_tail(self):
        sp = self._sp or self._last_sp
        return sp.stderr_tail if sp is not None else ()

    @property
    def _job(self):
        return self._sp.job if self._sp is not None else None

    def _why(self) -> str:
        sp = self._sp or self._last_sp
        return sp.why() if sp is not None else ""

    async def _open_stdio(self) -> None:
        sp = StdioProcess(self.command, env=self.env, cwd=self.cwd, label=self.label,
                          redact_values=self.redact_values, max_message_bytes=self.max_message_bytes,
                          logger=log)
        try:
            await sp.start(on_message=lambda line: self._on_message(line.decode("utf-8", "replace")),
                           on_exit=self._stdio_exited)
        except (OSError, ValueError) as e:
            raise MCPNotRunning(f"couldn't start {self.label}: {e}") from None
        self._sp = self._last_sp = sp
        self.mode = "stdio"
        self._reader = sp.reader

    def _stdio_exited(self, code: int | None, reason: str) -> None:
        self._ready = False
        self._fail_pending(MCPNotRunning(reason))
        log.info("mcp %s", reason)
        if self.on_exit is not None:
            try:
                r = self.on_exit(code, reason)
                if asyncio.iscoroutine(r):
                    asyncio.get_running_loop().create_task(r)
            except Exception:
                log.exception("mcp %s on_exit failed", self.label)

    async def _stop_stdio(self) -> None:
        sp, self._sp = self._sp, None
        if sp is not None:
            try:
                await sp.stop(STOP_GRACE_S)
            finally:
                self._fail_pending(MCPNotRunning(f"{self.label} stopped"))

    async def _teardown(self, exc: Exception) -> None:
        self._ready = False
        if self._sp is not None:
            await self._stop_stdio()
        reader, self._reader = self._reader, None
        if reader is not None and not reader.done():
            reader.cancel()
            try:
                await reader
            except BaseException:
                pass
        if self._resp is not None:
            try:
                self._resp.close()
            except Exception:
                pass
            self._resp = None
        if self._session is not None:
            try:
                await self._session.close()
            except Exception:
                pass
            self._session = None
        self._post_url = None
        self._http_session_id = None
        self.mode = None
        self._fail_pending(exc)

    def _fail_pending(self, exc: Exception) -> None:
        pending, self._pending = self._pending, {}
        for fut in pending.values():
            if not fut.done():
                fut.set_exception(exc)

    async def _read_stream(self, resp: aiohttp.ClientResponse, endpoint: asyncio.Future | None) -> None:
        parser = SSEParser()
        why = "the MCP server closed the stream"
        try:
            async for chunk in resp.content.iter_any():
                for ev, data in parser.feed(chunk):
                    if ev == "endpoint":
                        if endpoint is not None and not endpoint.done():
                            endpoint.set_result(data)
                    elif ev == "message":
                        await self._on_message(data)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            why = f"lost the connection to the MCP server ({type(e).__name__})"
        finally:
            self._ready = False
            if endpoint is not None and not endpoint.done():
                endpoint.set_exception(MCPProtocolError("stream closed before the endpoint event"))
            # a dropped stream fails the outstanding requests; the next call reconnects
            self._fail_pending(MCPNotRunning(why))

    async def _on_message(self, data: str) -> None:
        try:
            msg = json.loads(data)
        except ValueError:
            log.debug("mcp: non-JSON message ignored: %.80r", data)
            return
        for m in msg if isinstance(msg, list) else [msg]:
            if not isinstance(m, dict):
                continue
            if "id" in m and ("result" in m or "error" in m) and "method" not in m:
                fut = self._pending.pop(m["id"], None)
                if fut is not None and not fut.done():
                    fut.set_result(m)
            elif "method" in m and "id" in m:
                # server -> client request: answer ping, refuse the rest
                reply = ({"jsonrpc": "2.0", "id": m["id"], "result": {}} if m["method"] == "ping" else
                         {"jsonrpc": "2.0", "id": m["id"],
                          "error": {"code": -32601, "message": "method not supported by this client"}})
                try:
                    await self._post(reply)
                except Exception:
                    pass

    # ------------------------------------------------------------------ JSON-RPC plumbing
    async def _request(self, method: str, params: dict, timeout: float) -> dict:
        rid = next(self._ids)
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            await self._post({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
            try:
                msg = await asyncio.wait_for(asyncio.shield(fut), timeout)
            except asyncio.TimeoutError:
                raise MCPTimeout(f"{method} got no answer within {timeout:g} s") from None
        finally:
            self._pending.pop(rid, None)
        if "error" in msg:
            err = msg.get("error") or {}
            raise MCPToolError(str(err.get("message") or "error"), code=err.get("code"))
        res = msg.get("result")
        return res if isinstance(res, dict) else {}

    async def _notify(self, method: str, params: dict | None = None) -> None:
        await self._post({"jsonrpc": "2.0", "method": method, "params": params or {}})

    async def _post(self, msg: dict) -> None:
        if self.mode == "stdio":
            sp = self._sp
            if sp is None or not sp.alive:
                raise _Undelivered("the server process isn't running")
            # ASCII-escaped: valid UTF-8 for every server, also ones that read stdin as cp1252
            data = (json.dumps(msg, ensure_ascii=True) + "\n").encode("ascii")
            if len(data) > self.max_message_bytes:
                raise MCPProtocolError("the request is too large to send")
            try:
                await sp.send(data, self.post_timeout)
            except asyncio.TimeoutError:
                raise MCPTimeout("the MCP server did not read the request in time") from None
            except ProcessGone as e:
                raise MCPNotRunning(str(e)) from None
            return
        if self._session is None or self._post_url is None:
            raise _Undelivered("not connected")
        headers = {**self.headers, "Content-Type": "application/json"}
        if self.mode == "http":
            headers["Accept"] = "application/json, text/event-stream"
            if self._http_session_id:
                headers["Mcp-Session-Id"] = self._http_session_id
            if self.protocol_version:
                headers["MCP-Protocol-Version"] = self.protocol_version
        try:
            resp = await asyncio.wait_for(
                self._session.post(self._post_url, data=json.dumps(msg), headers=headers), self.post_timeout)
        except (aiohttp.ClientConnectorError, ConnectionRefusedError) as e:
            raise _Undelivered(f"{type(e).__name__}: {e}") from None
        except asyncio.TimeoutError:
            raise MCPTimeout("the MCP server did not accept the request in time") from None
        except aiohttp.ClientError as e:
            raise MCPNotRunning(f"{type(e).__name__}: {e}") from None
        async with resp:
            if resp.status in (404, 410) and msg.get("method") != "initialize":
                raise _Undelivered(f"session expired (HTTP {resp.status})")
            if resp.status in (401, 403):
                raise MCPConfigError(f"HTTP {resp.status}: the server refused the credentials")
            if resp.status in (404, 405) and self.mode == "http" and msg.get("method") == "initialize":
                raise MCPNotRunning(f"HTTP {resp.status}: no streamable HTTP MCP endpoint at {self.url}")
            if resp.status >= 400:
                body = (await resp.text())[:160]
                raise MCPProtocolError(f"HTTP {resp.status} for {msg.get('method') or 'reply'}"
                                       + (f": {body}" if body else ""))
            if self.mode != "http":
                return                              # legacy SSE: the answer comes on the stream
            sid = resp.headers.get("Mcp-Session-Id")
            if sid:
                self._http_session_id = sid
            ctype = resp.headers.get("Content-Type", "").lower()
            if resp.status == 202 or "id" not in msg:
                return
            if "text/event-stream" in ctype:
                parser = SSEParser()
                async for chunk in resp.content.iter_any():
                    for ev, data in parser.feed(chunk):
                        if ev == "message":
                            await self._on_message(data)
                    fut = self._pending.get(msg["id"])
                    if fut is None or fut.done():
                        break
            else:
                await self._on_message(await resp.text())
