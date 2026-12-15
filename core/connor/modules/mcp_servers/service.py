"""Service "mcp_servers": one MCP client per configured server, its tools offered to the model.

For every enabled server Connor connects (connor/mcp_client.py, the transport the user picked,
plus the auth header from the keyring), lists its tools and registers each one as a Connor tool
`mcp_<server>_<tool>` (tool_name(): the server's name isn't repeated when the tool's own name
starts with it; deferred: found through tool search; schema passed through; results
size-capped). Calls go through the per-server confirmation policy:

    all           every call asks first (default)
    non_readonly  calls of tools the server marks `readOnlyHint: true` run directly, others ask
    never         nothing asks (only for servers the user fully trusts)

stdio servers: Connor starts the program itself (connor/winproc.py: hidden, in a kill-on-close
job object, npm/npx shims unwrapped, never PowerShell), with the configured environment
(`secret:<name>` values come from the keyring at launch and are never logged) in its working
folder (default data/mcp/<server>/). A server that crashes after it was up is restarted with
backoff (BACKOFF_S); after MAX_CRASHES within CRASH_WINDOW_S it stays down with the reason
(LED err) until Test, a settings change or a reload. A connect that fails (the server exited
at startup, a website it needs was down, the URL didn't answer) is retried with the same
backoff and then every RETRY_EVERY_S for as long as the server stays on (LED amber, "retrying
in N s - reason"); a fault a retry can't fix (missing program, secret or folder, refused
credentials, wrong kind of endpoint) isn't retried, and neither is a server whose integration
reconnects on its own (Integration.reconnects_itself). Test, a settings change, turning the
server or the module off, a reload and shutdown end a pending retry. Turning the server, the
module or Connor off stops it cleanly (stdin closed -> wait -> terminate; the job ends anything
it started).

Integrations (integrations/): a server entry with `integration` gets that integration's
curated tools, prompt, vocabulary, cards, commands and status instead of its raw tools; the
integration uses this service's connection (there is only ever one per server).

Connor never connects anywhere except the URLs the user entered (a legacy server's SSE
endpoint must stay on the same origin). Tokens are never logged or put in settings.json.

Hub commands: mcp_servers.status, .test {name}, .set_token {name, token}, .reload,
.integrations, .install {package}, .installed, .uninstall {folder}. Events: mcp_servers.status
{servers: [...]} whenever a server's state changes, mcp_servers.install {stage, ...}.
"""
from __future__ import annotations

import asyncio
import base64
import importlib
import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Callable

from ... import cards as card_registry
from ... import llm, paths, secrets, winproc
from ...mcp_client import MCPClient, MCPConfigError, MCPError, MCPToolError
from ...tools.base import ToolResult, ToolSpec, registry
from . import install as installer
from . import directory, integrations
from .integrations.base import Integration, IntegrationContext
from .settings import MCPServer, token_secret

log = logging.getLogger(__name__)

MODULE_ID = "mcp_servers"
CONNECT_TIMEOUT_S = 15.0
STDIO_CONNECT_TIMEOUT_S = 45.0          # npm-installed servers can take a while on first start
CALL_TIMEOUT_S = 60.0
MAX_IMAGES = 3
MAX_IMAGE_B64 = 4_000_000
TOOL_NAME_MAX = 64
BACKOFF_S = (1.0, 2.0, 5.0, 10.0, 30.0)
MAX_CRASHES = 5
CRASH_WINDOW_S = 600.0
RETRY_EVERY_S = 300.0                   # a failed connect: after BACKOFF_S, again this often, never giving up
CANCEL_AGAIN_S = 5.0                    # a task that ignored a cancel gets another this often (_cancel_task)


class LaunchError(Exception):
    """A stdio server can't be started as configured (missing secret, folder, program)."""


def slug(s: str) -> str:
    return re.sub(r"_+", "_", re.sub(r"[^a-z0-9_]", "_", str(s or "").lower())).strip("_") or "tool"


def tool_name(server: str, tool: str, taken: set[str]) -> str:
    """The name Connor registers: mcp_<server>_<tool>, without the server's name a second time when
    the tool's own name starts with it (server 'store': 'store_get_price' -> mcp_store_get_price;
    directory.short_name). The mcp_<server>_ prefix keeps names apart across servers and from
    Connor's own tools; a name already taken gets _2, _3, ... The server is always called with the
    tool's real name (call())."""
    base = f"mcp_{server}_{slug(directory.short_name(server, tool))}"[:TOOL_NAME_MAX]
    name, n = base, 2
    while name in taken:
        suffix = f"_{n}"
        name = base[:TOOL_NAME_MAX - len(suffix)] + suffix
        n += 1
    return name


def input_schema(tool: dict) -> dict:
    s = tool.get("inputSchema")
    if not isinstance(s, dict) or s.get("type") != "object":
        return {"type": "object", "properties": {}}
    s = {k: v for k, v in s.items() if k not in ("$schema",)}
    s.setdefault("properties", {})
    return s


def is_read_only(tool: dict) -> bool:
    ann = tool.get("annotations") if isinstance(tool.get("annotations"), dict) else {}
    return ann.get("readOnlyHint") is True


def needs_confirm(policy: str, tool: dict) -> bool:
    if policy == "never":
        return False
    if policy == "non_readonly":
        return not is_read_only(tool)
    return True


def compact_json(text: str) -> str:
    """Many servers pretty-print JSON results; the indentation alone is often a third of the
    tokens. Re-serialize JSON text compactly (same data); anything else is returned unchanged."""
    s = text.strip()
    if len(s) < 2 or s[0] not in "[{" or s[-1] not in "]}":
        return text
    try:
        return json.dumps(json.loads(s), ensure_ascii=False, separators=(",", ":"))
    except ValueError:
        return text


def to_result(content: list, is_error: bool, max_chars: int, structured: Any = None) -> ToolResult:
    """MCP content blocks -> ToolResult (text capped at max_chars, a few images passed through)."""
    texts: list[str] = []
    images: list[dict] = []
    for b in content or []:
        if not isinstance(b, dict):
            continue
        t = b.get("type")
        if t == "text":
            texts.append(compact_json(str(b.get("text", ""))))
        elif t == "image" and len(images) < MAX_IMAGES and len(str(b.get("data", ""))) <= MAX_IMAGE_B64:
            mt = str(b.get("mimeType") or "image/png")
            if mt in ("image/png", "image/jpeg", "image/gif", "image/webp"):
                try:
                    base64.b64decode(str(b.get("data", "")), validate=True)
                    images.append({"type": "image", "source": {"type": "base64", "media_type": mt, "data": b["data"]}})
                except Exception:
                    texts.append("[an image the server sent could not be decoded]")
        elif t == "resource":
            r = b.get("resource") if isinstance(b.get("resource"), dict) else {}
            texts.append(f"[resource {r.get('uri', '')}]" + (f"\n{r['text']}" if r.get("text") else ""))
        elif t == "resource_link":
            texts.append(f"[resource link {b.get('uri', '')}: {b.get('name', '')}]")
        else:
            texts.append(json.dumps(b, ensure_ascii=False, default=str)[:500])
    if not texts and structured is not None:
        texts.append(json.dumps(structured, ensure_ascii=False, default=str))
    text = "\n".join(texts).strip() or ("(no output)" if not images else "")
    if len(text) > max_chars:
        cut = len(text) - max_chars
        text = text[:max_chars] + f"\n...[{cut} more characters cut]"
    if is_error:
        return ToolResult.error(text or "the MCP tool reported an error")
    blocks = ([{"type": "text", "text": text}] if text else []) + images
    return ToolResult(blocks or [{"type": "text", "text": "(no output)"}])


_LED = {"connected": "on", "connecting": "warn", "restarting": "warn", "error": "err", "off": "off"}


class ServerConn:
    def __init__(self, cfg: MCPServer, integration: Integration | None = None) -> None:
        self.cfg = cfg
        self.client: MCPClient | None = None
        self.state = "off" if not cfg.enabled else "connecting"
        self.error = ""
        self.tools: list[dict] = []
        self.registered: list[str] = []          # raw mcp_<name>_* tools
        self.dropped: list[str] = []             # tools the server offers beyond max_tools (not exposed)
        self.server_info: dict = {}
        self.last_ok: float | None = None
        self.task: asyncio.Task | None = None
        self.lock = asyncio.Lock()
        self.crashes: list[float] = []
        self.permanent = False                    # the last connect failed in a way a retry can't fix
        self.integration = integration
        self.ictx: IntegrationContext | None = None
        self.attached = False
        self.integration_error = ("" if integration or not cfg.integration
                                  else f"unknown integration '{cfg.integration}'")
        self.integration_tools: list[str] = []
        self.instructions = ""                    # the server's own usage notes (MCP initialize)
        self.auto_summary = ""                    # what it covers (directory.py), when not set by the user
        self.tools_sig = ""
        self.entry: directory.Entry | None = None
        self._unregister: list[Callable[[], None]] = []

    @property
    def name(self) -> str:
        return self.cfg.name

    def raw_tools_wanted(self) -> bool:
        return self.integration is None or self.integration.raw_tools

    def info(self) -> dict:
        led = _LED.get(self.state, "warn")
        n_tools = len(self.registered) + len(self.integration_tools)
        text = {"connected": f"Connected · {n_tools} tools", "connecting": "Connecting…",
                "restarting": "Restarting…", "error": "Error", "off": "Off"}.get(self.state, self.state)
        detail = self.error
        if self.state == "connected" and self.dropped and self.raw_tools_wanted():
            total = len(self.tools) + len(self.dropped)
            led = "warn"
            text = f"Connected · {n_tools} of {total} tools"
            detail = (f"{len(self.dropped)} tools are over this server's limit of {self.cfg.max_tools} and were left "
                      f"out: {', '.join(self.dropped[:8])}{' …' if len(self.dropped) > 8 else ''}. Raise “Max tools” "
                      f"to {min(200, total)} to offer all of them.")
        integ: dict | None = None
        if self.cfg.integration:
            integ = {"id": self.cfg.integration, "name": self.integration.name if self.integration else self.cfg.integration,
                     "attached": self.attached, "error": self.integration_error, "info": {}, "tools": list(self.integration_tools)}
            if self.attached and self.ictx is not None:
                try:
                    st = self.integration.status(self.ictx)
                    integ["info"] = self.integration.info(self.ictx) or {}
                except Exception as e:  # noqa: BLE001
                    st = None
                    integ["error"] = f"{type(e).__name__}: {e}"
                if st is not None and self.cfg.enabled:
                    led, text, detail = st.led, st.text, st.detail or detail
            elif self.integration_error and self.cfg.enabled:
                led, text, detail = "err", "Integration failed", self.integration_error
        c = self.client
        return {"name": self.cfg.name, "url": self.cfg.url, "transport": self.cfg.transport,
                "command": self.cfg.command if self.cfg.transport == "stdio" else "",
                "enabled": self.cfg.enabled, "confirm": self.cfg.confirm, "state": self.state,
                "led": led, "text": text, "error": self.error, "detail": detail,
                "tools": list(self.registered) + list(self.integration_tools), "dropped": list(self.dropped),
                "server": dict(self.server_info), "last_ok": self.last_ok,
                "summary": (getattr(self.cfg, "summary", "") or "").strip() or self.auto_summary
                           or (self.entry.summary if self.entry is not None else ""),
                "pid": c.pid if c is not None and self.cfg.transport == "stdio" and c.connected else None,
                "log": list(c.stderr_tail)[-6:] if c is not None and self.cfg.transport == "stdio" else [],
                "token_set": bool(secrets.get(token_secret(self.cfg.name))),
                "integration": integ}


class MCPServersService:
    name = "mcp_servers"

    def __init__(self, core, client_factory: Callable[[ServerConn], MCPClient] | None = None,
                 sleep: Callable[[float], Any] = asyncio.sleep) -> None:
        self.core = core
        self.hub = core.hub
        self._factory = client_factory or self._make_client
        self._sleep = sleep                      # the backoff waits (tests pass a fake clock)
        self.conns: dict[str, ServerConn] = {}
        self._lock = asyncio.Lock()
        self._sync_task: asyncio.Task | None = None
        self._emit_pending = False
        self._install_task: asyncio.Task | None = None
        self._commands: list[str] = []
        self._summary_tasks: set[asyncio.Task] = set()

    def cfg(self):
        return self.core.settings.s.modules.section(MODULE_ID)

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        cmds = {"mcp_servers.status": lambda data, client: {"servers": self.infos()},
                "mcp_servers.test": self._cmd_test, "mcp_servers.set_token": self._cmd_set_token,
                "mcp_servers.reload": self._cmd_reload,
                "mcp_servers.integrations": lambda data, client: {"integrations": integrations.catalog()},
                "mcp_servers.install": self._cmd_install, "mcp_servers.installed": self._cmd_installed,
                "mcp_servers.uninstall": self._cmd_uninstall}
        for name, fn in cmds.items():
            self.hub.command(name)(fn)
            self._commands.append(name)
        self.core.settings.on_change(self._on_settings)
        self._register_secrets()
        await self.sync()

    async def stop(self) -> None:
        self.core.settings.off_change(self._on_settings)
        if self._sync_task and not self._sync_task.done():
            self._sync_task.cancel()
        if self._install_task and not self._install_task.done():
            self._install_task.cancel()
        for name in list(self.conns):
            await self._drop(name)
        for name in self._commands:
            self.hub.handlers.pop(name, None)
        self._commands.clear()

    # ------------------------------------------------------------------ servers
    def infos(self) -> list[dict]:
        return [c.info() for c in self.conns.values()]

    def _register_secrets(self) -> None:
        """List exactly the key slots the configured servers use; slots of removed servers go away
        (a value that was stored for them stays in the Keys tab as 'no longer used')."""
        wanted: dict[str, str] = {}
        for s in self.cfg().servers:
            if s.transport != "stdio":
                wanted[token_secret(s.name)] = f"MCP server '{s.name}' token (optional)"
            for var, name in s.secret_refs().items():
                wanted.setdefault(name, f"MCP server '{s.name}': {var}")
        if secrets.sync_owned(MODULE_ID, wanted) and self.hub.loop is not None:
            self.hub.loop.call_soon_threadsafe(
                lambda: asyncio.ensure_future(self.hub.emit("secrets", secrets.status())))

    def _on_settings(self, new, changed: set[str]) -> None:
        if "modules" not in changed:
            return
        loop = self.hub.loop
        if loop is None:
            return

        def go():
            self._register_secrets()
            if self._sync_task and not self._sync_task.done():
                self._sync_task.cancel()
            self._sync_task = loop.create_task(self.sync())
        loop.call_soon_threadsafe(go)

    async def sync(self) -> None:
        """Make the connections match the settings (added / removed / changed servers)."""
        async with self._lock:
            want = {s.name: s for s in self.cfg().servers}
            for name, conn in list(self.conns.items()):
                s = want.get(name)
                if s is None or s.connection_key() != conn.cfg.connection_key():
                    await self._drop(name)
                elif s.integration_settings != conn.cfg.integration_settings:
                    old, conn.cfg = conn.cfg, s           # same connection, new integration settings
                    if conn.attached and conn.ictx is not None:
                        try:
                            conn.integration.on_settings(conn.ictx, conn.ictx.settings, old.integration_settings)
                        except Exception:
                            log.exception("integration %s on_settings failed", s.integration)
                else:
                    conn.cfg = s
            for name, s in want.items():
                if name in self.conns:
                    continue
                conn = self.conns[name] = ServerConn(s, integrations.get(s.integration) if s.integration else None)
                if s.enabled:
                    await self._update_attachment(conn)
                    conn.task = asyncio.get_running_loop().create_task(self._connect_retrying(conn), name=f"mcp-{name}")
        await self._emit()

    async def _drop(self, name: str) -> None:
        conn = self.conns.pop(name, None)
        if conn is None:
            return
        task = conn.task
        try:
            if task and task is not asyncio.current_task():
                await self._cancel_task(task)     # a connect or a pending retry
        finally:
            # The conn is already out of self.conns, so nothing else will ever close its client. A second
            # settings change cancels the sync that is running this drop, and that cancel can land in the
            # wait above: the cleanup runs anyway, shielded so a further cancel can't cut it short.
            if task and not task.done() and task is not asyncio.current_task():
                task.cancel()                     # (once more, in case the cancel above was swallowed)
            await asyncio.shield(self._close_conn(conn))

    async def _close_conn(self, conn: ServerConn) -> None:
        """Detach, unregister and close a conn that has left self.conns. Takes conn.lock after the
        integration is detached: a connect already in progress (Test, a token, an integration) finishes
        first and is then closed. (It can't wait on this: a dropped conn is refused by ensure_connected
        and _connect_locked, and the connect never takes the service lock the sync holds.)"""
        await self._detach(conn)
        async with conn.lock:
            self._unregister_raw(conn)
            client, conn.client = conn.client, None
            if client is not None:
                try:
                    await client.close()
                except Exception:
                    log.debug("closing %s failed", conn.name, exc_info=True)
            conn.state = "off"

    def _unregister_raw(self, conn: ServerConn) -> None:
        for t in conn.registered:
            registry.remove(t)
        conn.registered.clear()

    # ------------------------------------------------------------------ building a client
    def _headers(self, s: MCPServer) -> dict:
        tok = secrets.get(token_secret(s.name))
        if not tok:
            return {}
        return {s.auth_header: f"{s.auth_scheme} {tok}".strip() if s.auth_scheme else tok}

    def _cwd(self, s: MCPServer) -> Path:
        if s.cwd:
            p = Path(s.cwd)
            if not p.is_absolute():
                p = paths.ROOT / p
            if not p.is_dir():
                raise LaunchError(f"the working folder {p} doesn't exist")
            return p
        p = installer.guard(paths.DATA / "mcp" / s.name)
        p.mkdir(parents=True, exist_ok=True)
        return p

    def _stdio_env(self, s: MCPServer) -> tuple[dict[str, str], list[str]]:
        """(extra environment, secret values to redact). Raises LaunchError for a missing secret."""
        env, values = {}, []
        refs = s.secret_refs()
        for var, val in s.env.items():
            if var in refs:
                got = secrets.get(refs[var])
                if not got:
                    raise LaunchError(f"the secret '{refs[var]}' for {var} isn't set (Keys tab)")
                env[var] = got
                values.append(got)
            else:
                env[var] = val
        return env, values

    def _make_client(self, conn: ServerConn) -> MCPClient:
        s = conn.cfg
        if s.transport != "stdio":
            return MCPClient(s.url, client_name="connor", transport=s.transport, headers=self._headers(s))
        try:
            argv = winproc.resolve_command(s.command, s.args)
        except (FileNotFoundError, ValueError) as e:
            raise LaunchError(str(e)) from None
        extra, values = self._stdio_env(s)
        client = MCPClient(transport="stdio", command=argv, env=winproc.child_env(extra), cwd=str(self._cwd(s)),
                           label=s.name, redact_values=values, client_name="connor", init_timeout=40.0,
                           post_timeout=30.0)
        client.on_exit = lambda code, why, c=client: self._on_exit(conn, c, code, why)
        return client

    # ------------------------------------------------------------------ connecting
    async def _connect(self, conn: ServerConn) -> bool:
        async with conn.lock:
            ok = await self._connect_locked(conn)
        await self._update_attachment(conn)
        await self._notify_connection(conn, ok)
        await self._emit()
        return ok

    async def _notify_connection(self, conn: ServerConn, ok: bool) -> None:
        if conn.attached and conn.ictx is not None:
            try:
                await asyncio.wait_for(conn.integration.on_connection(conn.ictx, ok), 10.0)
            except Exception:
                log.exception("integration %s on_connection failed", conn.integration.id)

    async def _connect_retrying(self, conn: ServerConn) -> bool:
        """The first connect of an enabled server; if it fails and a retry can help, _supervise
        keeps trying (in this same task, so conn.task is the one thing to cancel)."""
        if await self._connect(conn):
            return True
        if self._retryable(conn):
            await self._supervise(conn, conn.error, startup=True)
        return conn.state == "connected"

    @staticmethod
    def _owns_retry(conn: ServerConn) -> bool:
        """False for a server whose integration reconnects on its own (foobar2000: on demand)."""
        return conn.integration is None or not conn.integration.reconnects_itself

    def _retryable(self, conn: ServerConn) -> bool:
        return (self._owns_retry(conn) and conn.cfg.enabled and self.conns.get(conn.name) is conn
                and not conn.permanent)

    @staticmethod
    async def _cancel_task(task: asyncio.Task) -> None:
        """Cancel a task and wait until it has really finished. A cancel can be swallowed (Python
        3.11's wait_for drops one that arrives as the inner call finishes), and a retry that went
        on would sleep up to RETRY_EVERY_S, so cancel again every CANCEL_AGAIN_S until it's done."""
        while not task.done():
            task.cancel()
            await asyncio.wait({task}, timeout=CANCEL_AGAIN_S)
        if not task.cancelled() and task.exception() is not None:
            log.warning("MCP task %s ended with %r", task.get_name(), task.exception())

    async def _stop_retry(self, conn: ServerConn) -> None:
        """End a pending retry or restart (and wait until it's gone) before connecting right now."""
        task = conn.task
        if task is not None and task is not asyncio.current_task() and self._owns_retry(conn):
            await self._cancel_task(task)

    def _schedule_retry(self, conn: ServerConn) -> None:
        """A connect made outside the retry loop (Test, a token, an integration) failed: start it."""
        if not self._retryable(conn) or (conn.task is not None and not conn.task.done()):
            return
        conn.task = asyncio.get_running_loop().create_task(
            self._supervise(conn, conn.error, startup=True), name=f"mcp-{conn.name}-retry")

    async def _connect_locked(self, conn: ServerConn) -> bool:
        s = conn.cfg
        if self.conns.get(conn.name) is not conn or not s.enabled:
            conn.state = "off"                    # dropped or turned off while this waited for the lock
            return False
        conn.state, conn.error, conn.permanent = "connecting", "", False
        await self._emit()
        self._unregister_raw(conn)
        old, conn.client = conn.client, None
        if old is not None:
            try:
                await old.close()
            except Exception:
                pass
        try:
            client = self._factory(conn)
        except (LaunchError, ValueError, OSError) as e:
            conn.state, conn.error, conn.permanent = "error", str(e)[:300], True      # a retry can't fix it
            log.info("MCP server %s: %s", s.name, conn.error)
            return False
        conn.client = client
        timeout = STDIO_CONNECT_TIMEOUT_S if s.transport == "stdio" else CONNECT_TIMEOUT_S
        try:
            await asyncio.wait_for(client.connect(), timeout)
            tools = await asyncio.wait_for(client.list_tools(), timeout)
        except (MCPError, asyncio.TimeoutError, OSError) as e:
            conn.state = "error"
            conn.error = "timed out" if isinstance(e, asyncio.TimeoutError) else str(e)[:300]
            conn.permanent = isinstance(e, MCPConfigError)
            # a failure that will be retried is logged once, by _supervise ("connect failed ...; retry N in S s")
            log.log(logging.DEBUG if self._retryable(conn) else logging.INFO, "MCP server %s: %s", s.name, conn.error)
            if s.transport == "stdio":
                await client.close()
            return False
        conn.server_info = dict(client.server_info or {})
        conn.instructions = str(getattr(client, "instructions", "") or "")
        offered = [t for t in tools if isinstance(t, dict) and t.get("name")]
        conn.tools = offered[:s.max_tools]
        conn.dropped = [t["name"] for t in offered[s.max_tools:]]
        if conn.dropped:
            log.warning("MCP server %s offers %d tools; its limit is %d, so %d were left out (first: %s)",
                        s.name, len(offered), s.max_tools, len(conn.dropped), ", ".join(conn.dropped[:5]))
        conn.tools_sig = directory.tools_hash(conn.tools)
        summary = self.summary_of(conn)
        if conn.raw_tools_wanted():
            taken = set(registry.tools)
            pairs = []
            for t in conn.tools:
                name = tool_name(s.name, t["name"], taken)
                taken.add(name)
                desc = str(t.get("description") or t.get("title") or t["name"]).strip()
                ro = " (read-only)" if is_read_only(t) else ""
                # A short server tag, not the server's summary: tool search (BM25) ranked a server's
                # tools nearly alike when all of them carried the same summary words (replayed real
                # searches: the right tool in the top 5 for 74% of searches with it, 85% with the
                # tag). What the server covers is in the system prompt's directory line, which tells
                # the model to search with the server's name, and the tag puts that name in every
                # tool's description.
                registry.add(ToolSpec(
                    name=name, description=f"[MCP server '{s.name}'{ro}] {desc}"[:1024],
                    params=input_schema(t), handler=self._handler(s.name, t), category="mcp", module=MODULE_ID,
                    eager=False))
                conn.registered.append(name)
                pairs.append((name, t))
            conn.entry = directory.build_entry(s.name, summary, pairs)
            self._maybe_summarize(conn)
        conn.state, conn.last_ok = "connected", time.time()
        log.info("MCP server %s connected: %d tools%s", s.name, len(conn.tools),
                 "" if conn.raw_tools_wanted() else f" (integration {s.integration})")
        return True

    async def ensure_connected(self, conn: ServerConn, force: bool = False) -> bool:
        """For integrations: connected now? (re)connect unless the server is off / removed."""
        if self.conns.get(conn.name) is not conn or not conn.cfg.enabled:
            return False
        if not force and conn.state == "connected" and conn.client is not None and conn.client.connected:
            return True
        if conn.lock.locked():
            async with conn.lock:
                pass
            if not force and conn.state == "connected" and conn.client is not None and conn.client.connected:
                return True
        await self._stop_retry(conn)              # connecting now replaces a pending retry / restart
        if force:
            conn.crashes.clear()
        ok = await self._connect(conn)
        if not ok:
            # Still down: hand over to the startup loop (a failed non-force connect and a Test alike). It
            # never gives up and doesn't count crashes (conn.crashes / MAX_CRASHES), by design: the cause
            # is often outside Connor. It stops for a permanent fault, a removed or disabled server, or an
            # integration that reconnects itself.
            self._schedule_retry(conn)
        return ok

    async def mark_lost(self, conn: ServerConn, reason: str) -> None:
        if conn.state == "connected":
            conn.state, conn.error = "error", str(reason)[:300]
            await self._emit()

    # ------------------------------------------------------------------ crashes (stdio)
    def _on_exit(self, conn: ServerConn, client: MCPClient, code: int | None, why: str) -> None:
        if conn.client is not client or self.conns.get(conn.name) is not conn:
            return
        if conn.state != "connected":
            return                                   # failed while connecting: _connect reports it
        conn.state, conn.error = "restarting", why[:300]
        self.schedule_emit()
        if conn.task is None or conn.task.done():
            conn.task = asyncio.get_running_loop().create_task(self._supervise(conn, why), name=f"mcp-{conn.name}-restart")

    async def _supervise(self, conn: ServerConn, why: str, startup: bool = False) -> None:
        """Bring a server that's down back, with backoff. After a crash (startup False) it gives up
        after MAX_CRASHES in CRASH_WINDOW_S. After a connect that failed (startup True) it never
        gives up - the cause is often outside Connor (a website that's down) - unless the failure
        is one a retry can't fix (conn.permanent), or the server is turned off / removed."""
        tries = 0
        while self.conns.get(conn.name) is conn and conn.cfg.enabled:
            tries += 1
            if startup:
                n = tries
                delay = BACKOFF_S[n - 1] if n <= len(BACKOFF_S) else RETRY_EVERY_S
                conn.state, conn.error = "restarting", f"retrying in {delay:g} s - {why}"[:300]
                log.info("MCP server %s: connect failed (%s); retry %d in %g s", conn.name, why, n, delay)
            else:
                now = time.monotonic()
                conn.crashes = [t for t in conn.crashes if now - t < CRASH_WINDOW_S] + [now]
                n = len(conn.crashes)
                if n > MAX_CRASHES:
                    conn.state = "error"
                    conn.error = f"stopped restarting after {MAX_CRASHES} crashes - last: {why}"[:300]
                    log.warning("MCP server %s: %s", conn.name, conn.error)
                    await self._update_attachment(conn)
                    await self._emit()
                    return
                delay = BACKOFF_S[min(n - 1, len(BACKOFF_S) - 1)]
                conn.state, conn.error = "restarting", f"restarting in {delay:g} s - {why}"[:300]
                log.info("MCP server %s crashed (%s); restart %d in %g s", conn.name, why, n, delay)
            await self._emit()
            await self._sleep(delay)
            if self.conns.get(conn.name) is not conn:
                return                                # (turning it off drops the conn, which cancels this task)
            if await self._connect(conn):
                return
            why = conn.error
            if startup and conn.permanent:
                return                                # a retry can't fix it: the error stays shown

    # ------------------------------------------------------------------ integrations
    async def _update_attachment(self, conn: ServerConn) -> None:
        integ = conn.integration
        if integ is None or self.conns.get(conn.name) is not conn:
            return
        live = conn.state in ("connected", "restarting")
        want = conn.cfg.enabled and (not integ.needs_connection or live)
        if want and not conn.attached:
            await self._attach(conn)
        elif not want and conn.attached:
            await self._detach(conn)

    async def _attach(self, conn: ServerConn) -> None:
        integ = conn.integration
        ictx = IntegrationContext(self, conn, integ)
        conn.ictx, conn.attached, conn.integration_error = ictx, True, ""
        try:
            if integ.tools_module:
                mod = importlib.import_module(integ.tools_module)
                for spec in mod.TOOLS.specs:
                    registry.add(spec)
                    conn.integration_tools.append(spec.name)
            for spec in integ.cards or []:
                spec.owner = MODULE_ID
                conn._unregister.append(card_registry.register(spec))
            await asyncio.wait_for(integ.attach(ictx), 20.0)
            log.info("MCP server %s: integration %s attached", conn.name, integ.id)
        except Exception as e:  # noqa: BLE001 - never take the module down
            log.exception("integration %s failed to attach", integ.id)
            await self._detach(conn)
            conn.integration_error = f"{type(e).__name__}: {e}"[:300]
        self._mm_changed()

    async def _detach(self, conn: ServerConn) -> None:
        if not conn.attached:
            return
        conn.attached = False
        ictx, conn.ictx = conn.ictx, None
        try:
            if ictx is not None:
                await asyncio.wait_for(conn.integration.detach(ictx), 8.0)
        except Exception:
            log.exception("integration %s detach failed", conn.integration.id)
        if ictx is not None:
            await ictx._teardown()
        for name in conn.integration_tools:
            registry.remove(name)
        conn.integration_tools.clear()
        for unreg in conn._unregister:
            try:
                unreg()
            except Exception:
                pass
        conn._unregister.clear()
        self._mm_changed()

    def _mm_changed(self) -> None:
        fn = getattr(getattr(self.core, "modules", None), "status_changed", None)
        if fn is not None:
            fn(MODULE_ID)

    def attached(self) -> list[ServerConn]:
        return [c for c in self.conns.values() if c.attached and c.ictx is not None]

    async def update_integration_settings(self, server: str, patch: dict) -> None:
        servers = [s.model_dump() for s in self.cfg().servers]
        for s in servers:
            if s["name"] == server:
                s["integration_settings"] = {**(s.get("integration_settings") or {}), **(patch or {})}
        new = self.core.settings.update({"modules": {MODULE_ID: {"servers": servers}}})
        await self.hub.emit("settings", {"settings": new.model_dump()})

    # contributions of attached integrations (the module adds them to prompt / vocabulary)
    def prompts(self) -> list[str]:
        out = []
        d = self.directory_prompt()
        if d:
            out.append(d)
        for c in self.attached():
            try:
                t = c.integration.prompt(c.ictx)
            except Exception:
                log.exception("integration %s prompt failed", c.integration.id)
                continue
            if t and t.strip():
                out.append(t.strip())
        # the user's own notes per server (how its tools really behave, defaults to use, ...)
        for c in self.conns.values():
            note = (getattr(c.cfg, "notes", "") or "").strip()
            if note and c.cfg.enabled and c.state == "connected":
                out.append(f"- Notes for the tools of MCP server '{c.cfg.name}' (mcp_{c.cfg.name}_*), from the user: "
                           + self._with_registered_names(c, note[:2000]))
        return out

    @staticmethod
    def _registered_names(conn: ServerConn) -> dict[str, str]:
        """The server's own tool name -> the name Connor registered for it."""
        if conn.entry is None:
            return {}
        return {t["raw"]: t["name"] for t in conn.entry.tools if t.get("raw")}

    def _with_registered_names(self, conn: ServerConn, text: str) -> str:
        """The user's notes name tools the way the server does ('store_get_price'), or by the name
        Connor registered before the server's name stopped being repeated (mcp_store_store_get_price);
        the model knows them as mcp_store_get_price, so both are written as the registered name.
        Only identifier-like names (with _ - . or camelCase): a tool called 'search' stays prose."""
        reg = {raw: name for raw, name in self._registered_names(conn).items()
               if re.search(r"[_.-]|[a-z][A-Z]", raw)}
        for raw, name in list(self._registered_names(conn).items()):
            old = f"mcp_{conn.name}_{slug(raw)}"[:TOOL_NAME_MAX]
            if old != name:
                reg.setdefault(old, name)
        if not reg:
            return text
        pattern = "|".join(re.escape(r) for r in sorted(reg, key=len, reverse=True))
        return re.sub(rf"(?<![\w.-])(?:{pattern})(?![\w-])", lambda m: reg[m.group(0)], text)

    def _words(self, attr: str) -> list[str]:
        out: list[str] = []
        for c in self.attached():
            try:
                out += list(getattr(c.integration, attr)(c.ictx) or [])
            except Exception:
                log.debug("integration %s %s failed", c.integration.id, attr, exc_info=True)
        return out

    def vocab_words(self) -> list[str]:
        return self._words("vocab_words")

    def vocab_bias(self) -> list[str]:
        return self._words("vocab_bias")

    # ------------------------------------------------------------------ directory (directory.py)
    def _summaries_path(self) -> Path:
        return paths.DATA / "modules" / MODULE_ID / "summaries.json"

    def _summary_cache(self) -> dict:
        try:
            return json.loads(self._summaries_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def summary_of(self, conn: ServerConn) -> str:
        """The user's line, else the cached generated one (same tool list), else a basic one."""
        own = (getattr(conn.cfg, "summary", "") or "").strip()
        if own:
            return own
        if conn.auto_summary:
            return conn.auto_summary
        hit = self._summary_cache().get(conn.name) or {}
        if hit.get("sig") == conn.tools_sig and hit.get("summary"):
            conn.auto_summary = str(hit["summary"])
            return conn.auto_summary
        return directory.basic_summary(conn.name, conn.instructions, conn.tools)

    def _maybe_summarize(self, conn: ServerConn) -> None:
        """Once per server + tool list: a short model-written summary (cached on disk)."""
        if (getattr(conn.cfg, "summary", "") or "").strip() or conn.auto_summary:
            return
        agent = self.core.services.get("agent")
        if agent is None or not hasattr(agent, "client"):
            return
        sig = conn.tools_sig

        async def go():
            try:
                model = llm.fast(self.core.settings.s)
                client = agent.client(model)
                if client is None:
                    return
                text = await asyncio.wait_for(directory.llm_summary(client, model, conn.name, conn.instructions,
                                                                    conn.tools), 45)
            except Exception as e:  # noqa: BLE001 - the basic summary stays
                log.info("MCP server %s: summary not generated (%s)", conn.name, e)
                return
            if not text or self.conns.get(conn.name) is not conn or conn.tools_sig != sig:
                return
            conn.auto_summary = text
            cache = self._summary_cache()
            cache[conn.name] = {"sig": sig, "summary": text}
            try:
                p = self._summaries_path()
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
            except OSError:
                log.debug("couldn't save MCP summaries", exc_info=True)
            if conn.entry is not None:          # same tools, the new summary's words for matching
                conn.entry = directory.Entry(conn.name, text, conn.entry.tools,
                                             set(directory.words(conn.name)) | set(directory.words(text)))
            log.info("MCP server %s summarized: %s", conn.name, text)
        task = asyncio.get_running_loop().create_task(go(), name=f"mcp-summary-{conn.name}")
        self._summary_tasks.add(task)
        task.add_done_callback(self._summary_tasks.discard)

    def directory_entries(self) -> list[directory.Entry]:
        return [c.entry for c in self.conns.values()
                if c.entry is not None and c.cfg.enabled and c.state == "connected" and c.raw_tools_wanted()]

    def directory_prompt(self) -> str:
        lines = []
        for c in self.conns.values():
            if not (c.cfg.enabled and c.state == "connected" and c.raw_tools_wanted() and c.entry is not None):
                continue
            reg = self._registered_names(c)        # the names the model calls, not the server's own
            keys = ", ".join(reg.get(n, n) for n in directory.key_tools(c.name, c.tools, 6))
            lines.append(f"  - {c.name}: {self.summary_of(c)}. Tools named mcp_{c.name}_* (e.g. {keys}).")
        if not lines:
            return ""
        return ("- Connected MCP servers (their tools load through tool search - search with the server name "
                "plus the task words). When one of them covers a request, use it INSTEAD of web search; use "
                "the web only for what they don't cover. \"check X\" / \"use X\" naming a server means that "
                "server:\n" + "\n".join(lines))

    def turn_hint(self, text: str) -> str | None:
        entries = self.directory_entries()
        return directory.hint(text, entries) if entries else None

    def has_raw_servers(self) -> bool:
        return any(c.cfg.enabled and c.raw_tools_wanted() for c in self.conns.values())

    # ------------------------------------------------------------------ tool calls
    def _handler(self, server: str, tool: dict):
        async def handler(ctx, **args):
            return await self.call(ctx, server, tool, args)
        return handler

    async def call(self, ctx, server: str, tool: dict, args: dict) -> ToolResult:
        conn = self.conns.get(server)
        if conn is None or conn.client is None or conn.state not in ("connected",):
            return ToolResult.error(f"The MCP server '{server}' isn't connected.")
        s = conn.cfg
        if needs_confirm(s.confirm, tool):
            detail = json.dumps(args, ensure_ascii=False, indent=1, default=str)
            if len(detail) > 700:
                detail = detail[:700] + "…"
            label = str(tool.get("title") or tool["name"])
            where = s.url if s.transport != "stdio" else f"program {Path(s.command).name}"
            ok = await ctx.confirm(f"Run {label} on {server}?", f"Server: {server} ({where})\nTool: {tool['name']}\n{detail}",
                                   kind="mcp_tool", spoken=f"Run {label.replace('_', ' ')} on {server}? Say yes or no.")
            if not ok:
                return ToolResult.text("Cancelled - the tool was not run.")
        else:
            log.info("mcp %s: %s ran without asking (the server's Confirm: %s)", server, tool["name"], s.confirm)
        try:
            res = await conn.client.request("tools/call", {"name": tool["name"], "arguments": args or {}},
                                            timeout=CALL_TIMEOUT_S)
        except MCPToolError as e:
            return ToolResult.error(f"{server} reported an error: {str(e)[:500]}")
        except MCPError as e:
            if conn.state == "connected" and s.transport != "stdio":
                conn.state, conn.error = "error", str(e)[:300]
                await self._emit()
            return ToolResult.error(f"Lost the connection to the MCP server '{server}'.")
        conn.last_ok = time.time()
        return to_result(list(res.get("content") or []), bool(res.get("isError")), s.max_result_chars,
                         res.get("structuredContent"))

    # ------------------------------------------------------------------ status
    def status_summary(self) -> tuple[str, str, str]:
        servers = [c for c in self.conns.values() if c.cfg.enabled]
        if not self.conns:
            return "off", "No servers", "Add an MCP server in the Modules tab."
        if not servers:
            return "off", "All servers off", ""
        infos = {c.name: c.info() for c in servers}
        ok = [c for c in servers if infos[c.name]["led"] == "on"]
        bad = [c for c in servers if infos[c.name]["led"] == "err"]
        n_tools = sum(len(c.registered) + len(c.integration_tools) for c in servers)
        detail = "\n".join(f"{c.name}: {infos[c.name]['detail'] or infos[c.name]['text']}" for c in bad)
        if bad and not ok:
            return "err", f"{len(bad)} server{'s' if len(bad) > 1 else ''} failing", detail
        if bad or len(ok) < len(servers):
            return "warn", f"{len(ok)}/{len(servers)} connected · {n_tools} tools", detail
        return "on", f"{len(ok)} connected · {n_tools} tools", ""

    async def _emit(self) -> None:
        self._emit_pending = False
        try:
            await self.hub.emit("mcp_servers.status", {"servers": self.infos()})
        except Exception:
            log.debug("mcp_servers.status emit failed", exc_info=True)
        self._mm_changed()

    def schedule_emit(self) -> None:
        """Emit soon (coalesced; callable from sync code on the loop or another thread)."""
        if self._emit_pending:
            return
        loop = self.hub.loop
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        target = running if running is not None and (loop is None or loop is running) else loop
        if target is None:
            return
        self._emit_pending = True
        target.call_soon_threadsafe(lambda: target.create_task(self._emit()))

    # ------------------------------------------------------------------ commands
    async def _cmd_test(self, data: dict, client=None) -> dict:
        name = str((data or {}).get("name") or "")
        conn = self.conns.get(name)
        if conn is None:
            return {"ok": False, "error": f"no MCP server named {name!r}"}
        if not conn.cfg.enabled:
            return {"ok": False, "error": f"the server '{name}' is turned off"}
        ok = await self.ensure_connected(conn, force=True)       # also ends a pending retry / restart
        out = conn.info()
        out["ok"] = ok
        if not ok:
            out["error"] = conn.error or "could not connect"
        return out

    async def _cmd_set_token(self, data: dict, client=None) -> dict:
        name = str((data or {}).get("name") or "")
        if name not in {s.name for s in self.cfg().servers}:
            return {"ok": False, "error": f"no MCP server named {name!r}"}
        secrets.register(token_secret(name), f"MCP server '{name}' token (optional)", owner=MODULE_ID)
        secrets.set(token_secret(name), (data or {}).get("token") or None)
        await self.hub.emit("secrets", secrets.status())
        conn = self.conns.get(name)
        if conn is not None and conn.cfg.enabled:
            await self.ensure_connected(conn, force=True)
        return {"ok": True, "token_set": bool(secrets.get(token_secret(name)))}

    async def _cmd_reload(self, data: dict, client=None) -> dict:
        for name in list(self.conns):
            await self._drop(name)
        await self.sync()
        return {"servers": self.infos()}

    # private package installs (install.py)
    async def _cmd_install(self, data: dict, client=None) -> dict:
        spec = str((data or {}).get("package") or "").strip()
        kind = str((data or {}).get("kind") or "npm")
        try:
            name, _ = installer.parse_any(spec, kind)
        except installer.InstallError as e:
            return {"ok": False, "error": str(e)}
        if self._install_task is not None and not self._install_task.done():
            return {"ok": False, "error": "another install is still running"}
        self._install_task = asyncio.get_running_loop().create_task(self._run_install(spec, name, kind),
                                                                    name="mcp-install")
        return {"ok": True, "started": True, "package": name, "kind": kind}

    async def _run_install(self, spec: str, name: str, kind: str = "npm") -> None:
        async def ev(stage: str, **kw) -> None:
            await self.hub.emit("mcp_servers.install", {"stage": stage, "package": name, "kind": kind, **kw})
        folder = installer.install_dir(name, kind)
        what = ("Python package (installed with Connor's own uv; if no installed Python fits, uv downloads one "
                "into Connor's tools folder)" if kind == "uv" else "npm package")
        ok = await self.hub.confirm(
            f"Install {spec} for Connor?",
            f"{what} {spec} goes into {folder} (only Connor uses it; nothing is installed globally "
            "or added to other apps). Install scripts of the package run on this PC.",
            kind="mcp_install", spoken=f"Install the package {name.split('/')[-1]} for Connor? Say yes or no.")
        if not ok:
            await ev("cancelled")
            return
        await ev("installing", line=("uv tool install " if kind == "uv" else "npm install ") + spec)
        try:
            result = await installer.install(
                spec, kind=kind, progress=lambda line: self.hub.emit_threadsafe(
                    "mcp_servers.install", {"stage": "progress", "package": name, "line": line}))
        except (installer.InstallError, OSError) as e:
            await ev("error", error=str(e)[:400])
            return
        except asyncio.CancelledError:
            await ev("error", error="cancelled")
            raise
        await ev("done", result=result)

    def _cmd_installed(self, data: dict, client=None) -> dict:
        return {"packages": installer.installed(), "dir": str(installer.base_dir())}

    def _cmd_uninstall(self, data: dict, client=None) -> dict:
        folder = str((data or {}).get("folder") or "")
        used = [s.name for s in self.cfg().servers
                if any(installer.inside(Path(a), installer.base_dir() / folder) for a in [s.command, *s.args] if a)]
        if used and folder:
            return {"ok": False, "error": f"still used by the server{'s' if len(used) > 1 else ''} {', '.join(used)} - "
                                          "remove the server first"}
        try:
            installer.uninstall(folder)
        except (installer.InstallError, OSError) as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "packages": installer.installed()}
