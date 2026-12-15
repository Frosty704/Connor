"""mcp_servers: a connect that fails is retried (backoff 1, 2, 5, 10, 30 s, then every 5 minutes, for
as long as the server stays on), visibly (state "restarting", amber, "retrying in N s - reason"),
except faults a retry can't fix and servers whose integration reconnects on its own. Test, a
settings change, turning the server or the module off, a reload and shutdown end a pending retry
without leaving a task or a process behind. A fake client factory and a fake clock: nothing waits."""
from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

import pytest
import pytest_asyncio

from connor.mcp_client import MCPConfigError, MCPNotRunning, MCPProtocolError, MCPTimeout
from connor.modules import discover
from connor.modules.mcp_servers import integrations
from connor.modules.mcp_servers import service as S
from connor.modules.mcp_servers.integrations.base import Integration
from connor.tools import registry

FAIL = MCPNotRunning("exit code 1: Failed to fetch OpenAPI spec (504)")
WHY = "exit code 1: Failed to fetch OpenAPI spec (504)"
FAKE_STDIO = str(Path(__file__).with_name("fake_stdio_mcp.py"))


async def quiet(n: int = 300) -> None:
    """Let every ready task run (nothing here waits on real time)."""
    for _ in range(n):
        await asyncio.sleep(0)


async def until(pred, n: int = 3000) -> bool:
    for _ in range(n):
        if pred():
            return True
        await asyncio.sleep(0)
    return pred()


async def real_until(pred, n: int = 500, dt: float = 0.02) -> bool:
    for _ in range(n):
        if pred():
            return True
        await asyncio.sleep(dt)
    return pred()


def mcp_tasks() -> list[asyncio.Task]:
    return [t for t in asyncio.all_tasks() if t.get_name().startswith("mcp-") and not t.done()]


class Clock:
    """The service's sleep: records the delay and blocks until the test wakes it."""

    def __init__(self) -> None:
        self.delays: list[float] = []
        self.waiting: list[asyncio.Future] = []
        self.stubborn = False                    # True: the next sleep ignores one cancel (see _cancel_task)

    async def sleep(self, delay: float) -> None:
        self.delays.append(delay)
        fut = asyncio.get_running_loop().create_future()
        self.waiting.append(fut)
        try:
            try:
                await fut
            except asyncio.CancelledError:
                if not self.stubborn:
                    raise
                self.stubborn = False            # swallowed, as Python 3.11's wait_for can: it sleeps on
                self.waiting.remove(fut)
                fut = asyncio.get_running_loop().create_future()
                self.waiting.append(fut)
                await fut
        finally:
            self.waiting.remove(fut)

    async def tick(self) -> None:
        """Wake the sleeping retry; it runs its attempt and, if that fails, goes back to sleep."""
        assert self.waiting, "nothing is waiting to retry"
        self.waiting[0].set_result(None)
        await quiet()


class Factory:
    """Stands in for _make_client. script(name, *outcomes, then=None): what each attempt does -
    an exception raised by connect(), Launch(exc) raised by the factory itself, 'hang', or None
    (connects); `then` is what every attempt after the listed ones does."""

    class Launch:
        def __init__(self, exc: Exception) -> None:
            self.exc = exc

    def __init__(self) -> None:
        self.plans: dict[str, tuple[list, object]] = {}
        self.attempts: dict[str, int] = {}
        self.clients: list["FakeClient"] = []

    def script(self, name: str, *outcomes, then=None) -> None:
        self.plans[name] = (list(outcomes), then)

    def __call__(self, conn) -> "FakeClient":
        name = conn.name
        self.attempts[name] = self.attempts.get(name, 0) + 1
        queue, then = self.plans.get(name, ([], None))
        outcome = queue.pop(0) if queue else then
        if isinstance(outcome, Factory.Launch):
            raise outcome.exc
        c = FakeClient(name, outcome)
        self.clients.append(c)
        return c


class FakeClient:
    pid = None
    stderr_tail: tuple = ()
    last_error = None
    instructions = ""

    def __init__(self, name: str, outcome) -> None:
        self.name, self.outcome = name, outcome
        self.connected = False
        self.closed = False
        self.server_info = {"name": "fake", "version": "1"}
        self.on_exit = None
        self.release = asyncio.Event()           # "slow_cancel": lets a cancelled connect finish unwinding

    async def connect(self) -> None:
        if self.outcome == "hang":
            await asyncio.Event().wait()
        if self.outcome == "slow_cancel":        # a connect that takes a while to wind down when cancelled
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await self.release.wait()
                raise
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        self.connected = True

    async def list_tools(self) -> list[dict]:
        return [{"name": "echo", "description": "Echo", "inputSchema": {"type": "object", "properties": {}}}]

    async def close(self) -> None:
        self.closed, self.connected = True, False


class Rig:
    def __init__(self, core) -> None:
        self.core, self.clock, self.factory = core, Clock(), Factory()
        self.svc: S.MCPServersService | None = None

    async def start(self, servers: list[dict]) -> S.MCPServersService:
        self.core.settings.update({"modules": {"enabled": {"mcp_servers": True}, "mcp_servers": {"servers": servers}}})
        self.svc = S.MCPServersService(self.core, client_factory=self.factory, sleep=self.clock.sleep)
        await self.svc.start()
        return self.svc

    def conn(self, name: str = "site") -> S.ServerConn:
        return self.svc.conns[name]

    def state(self, name: str = "site") -> str | None:
        c = self.svc.conns.get(name)                             # briefly missing while a settings change swaps it
        return c.state if c is not None else None

    async def test_cmd(self, name: str = "site") -> dict:
        return await self.core.hub.handlers["mcp_servers.test"]({"name": name}, None)

    async def close(self) -> None:
        if self.svc is not None:
            await self.svc.stop()


@pytest_asyncio.fixture
async def rig(mini_core):
    r = Rig(mini_core)
    yield r
    await r.close()
    assert mcp_tasks() == []


def site(name: str = "site", **kw) -> dict:
    return {"name": name, "url": "http://127.0.0.1:9/mcp", "confirm": "never", **kw}


def local(name: str = "site", **kw) -> dict:
    return {"name": name, "transport": "stdio", "command": sys.executable, "args": [FAKE_STDIO], "confirm": "never", **kw}


# --------------------------------------------------------------------------- the retry itself
async def test_failed_connect_is_retried_with_backoff_until_it_connects(rig, caplog):
    caplog.set_level(logging.INFO, logger="connor.modules.mcp_servers.service")
    rig.factory.script("site", FAIL, FAIL)                      # the 3rd attempt connects
    svc = await rig.start([site()])
    conn = rig.conn()
    assert await until(lambda: conn.state == "restarting" and rig.clock.delays == [1.0])
    info = svc.infos()[0]                                       # what the renderer shows, unchanged shape
    assert (info["state"], info["led"], info["text"]) == ("restarting", "warn", "Restarting…")
    assert info["error"] == info["detail"] == f"retrying in 1 s - {WHY}"
    await rig.clock.tick()
    assert conn.state == "restarting" and rig.clock.delays == [1.0, 2.0]
    assert conn.error == f"retrying in 2 s - {WHY}"
    await rig.clock.tick()
    assert await until(lambda: conn.state == "connected")
    assert rig.factory.attempts["site"] == 3 and rig.clock.delays == [1.0, 2.0]
    assert conn.error == "" and "mcp_site_echo" in registry.tools and conn.task.done()
    assert svc.infos()[0]["led"] == "on" and rig.clock.waiting == [] and mcp_tasks() == []
    retry_lines = [r for r in caplog.records if r.levelno == logging.INFO and "retry" in r.getMessage()]
    assert [r.getMessage() for r in retry_lines] == [
        f"MCP server site: connect failed ({WHY}); retry 1 in 1 s",
        f"MCP server site: connect failed ({WHY}); retry 2 in 2 s"]
    # one INFO line per failed attempt (the 2 above), not two: the third attempt only adds "connected"
    infos = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO and r.name.endswith("mcp_servers.service")]
    assert [m for m in infos if "connected" not in m] == [r.getMessage() for r in retry_lines], infos


async def test_backoff_then_every_five_minutes_and_never_gives_up(rig):
    rig.factory.script("site", then=FAIL)
    await rig.start([site()])
    conn = rig.conn()
    for _ in range(9):
        assert await until(lambda: len(rig.clock.waiting) == 1)
        await rig.clock.tick()
    assert await until(lambda: len(rig.clock.waiting) == 1)
    assert rig.clock.delays == [1.0, 2.0, 5.0, 10.0, 30.0, 300.0, 300.0, 300.0, 300.0, 300.0]
    assert rig.clock.delays[:5] == list(S.BACKOFF_S) and rig.clock.delays[5] == S.RETRY_EVERY_S
    assert conn.state == "restarting" and conn.error == f"retrying in 300 s - {WHY}"
    assert rig.svc.status_summary()[0] == "warn"                # amber, not "failing"


@pytest.mark.parametrize("exc, text", [
    (MCPNotRunning("can't reach http://127.0.0.1:9/mcp: refused"), "can't reach http://127.0.0.1:9/mcp: refused"),
    (MCPTimeout("initialize got no answer within 15 s"), "initialize got no answer within 15 s"),
    (asyncio.TimeoutError(), "timed out"),
    (ConnectionResetError("reset"), "reset"),
    (MCPProtocolError("HTTP 504 for initialize: Gateway Time-out"), "HTTP 504 for initialize: Gateway Time-out"),
])
async def test_faults_that_can_pass_by_themselves_are_retried(rig, exc, text):
    rig.factory.script("site", then=exc)
    await rig.start([site()])
    assert await until(lambda: rig.clock.delays == [1.0])
    assert rig.conn().error == f"retrying in 1 s - {text}"


# --------------------------------------------------------------------------- faults a retry can't fix
@pytest.mark.parametrize("plan", [
    Factory.Launch(S.LaunchError("the secret 'x_key' for X_TOKEN isn't set (Keys tab)")),
    Factory.Launch(S.LaunchError("the program 'nope' was not found")),
    Factory.Launch(ValueError("stdio transport needs a command")),
    MCPConfigError("HTTP 403: the server refused the credentials"),
    MCPConfigError("HTTP 405: http://127.0.0.1:9/mcp is not a legacy SSE endpoint (try the streamable HTTP transport)"),
])
async def test_faults_a_retry_cannot_fix_are_not_retried(rig, plan):
    rig.factory.script("site", then=plan)
    svc = await rig.start([site()])
    conn = rig.conn()
    assert await until(lambda: conn.state == "error" and conn.task.done())
    await quiet()
    assert rig.clock.delays == [] and rig.factory.attempts["site"] == 1
    assert conn.permanent and svc.infos()[0]["led"] == "err" and mcp_tasks() == []
    assert svc.status_summary()[0] == "err"


async def test_a_fault_that_turns_permanent_between_retries_stops_the_loop(rig):
    rig.factory.script("site", FAIL, Factory.Launch(S.LaunchError("the secret 'x_key' for X_TOKEN isn't set (Keys tab)")))
    await rig.start([site()])
    conn = rig.conn()
    assert await until(lambda: rig.clock.delays == [1.0])
    await rig.clock.tick()
    assert await until(lambda: conn.task.done())
    assert conn.state == "error" and "x_key" in conn.error and rig.clock.delays == [1.0]


async def test_real_launch_errors_are_not_retried(mini_core, keyring_store):
    """The real client factory: a missing secret and a missing program stay errors."""
    clock = Clock()
    mini_core.settings.update({"modules": {"enabled": {"mcp_servers": True}, "mcp_servers": {"servers": [
        local("nokey", env={"X_TOKEN": "secret:not_set_anywhere"}),
        {"name": "noprog", "transport": "stdio", "command": "surely-not-a-program-xyz"}]}}})
    svc = S.MCPServersService(mini_core, sleep=clock.sleep)
    await svc.start()
    try:
        assert await real_until(lambda: all(c.state == "error" for c in svc.conns.values()))
        await quiet()
        assert clock.delays == [] and mcp_tasks() == []
        assert "not_set_anywhere" in svc.conns["nokey"].error and "not found" in svc.conns["noprog"].error
    finally:
        await svc.stop()


@pytest.fixture
def keyring_store(monkeypatch):
    from connor import secrets
    store: dict = {}
    monkeypatch.setattr(secrets.keyring, "get_password", lambda svc, name: store.get(name))
    monkeypatch.setattr(secrets.keyring, "set_password", lambda svc, name, v: store.__setitem__(name, v))
    monkeypatch.setattr(secrets.keyring, "delete_password", lambda svc, name: store.pop(name, None))
    return store


# --------------------------------------------------------------------------- ending a pending retry
async def test_turning_the_server_off_during_backoff_cancels_the_retry(rig):
    rig.factory.script("site", then=FAIL)
    await rig.start([site()])
    assert await until(lambda: rig.clock.delays == [1.0])
    old = rig.conn()
    rig.core.settings.update({"modules": {"mcp_servers": {"servers": [site(enabled=False)]}}})
    assert await until(lambda: rig.state() == "off" and rig.clock.waiting == [])
    await quiet()
    assert mcp_tasks() == [] and old.task.done() and rig.factory.attempts["site"] == 1
    assert rig.clock.delays == [1.0] and rig.factory.clients[-1].closed
    assert rig.svc.infos()[0]["led"] == "off"


async def test_removing_the_server_during_backoff_cancels_the_retry(rig):
    rig.factory.script("site", then=FAIL)
    await rig.start([site()])
    assert await until(lambda: rig.clock.delays == [1.0])
    rig.core.settings.update({"modules": {"mcp_servers": {"servers": []}}})
    assert await until(lambda: "site" not in rig.svc.conns and rig.clock.waiting == [])
    await quiet()
    assert mcp_tasks() == [] and rig.factory.attempts["site"] == 1 and rig.factory.clients[-1].closed


async def test_a_settings_change_replaces_the_retry_and_starts_the_backoff_again(rig):
    rig.factory.script("site", then=FAIL)
    await rig.start([site()])
    assert await until(lambda: rig.clock.delays == [1.0])
    await rig.clock.tick()
    assert await until(lambda: rig.clock.delays == [1.0, 2.0])
    old = rig.conn()
    rig.core.settings.update({"modules": {"mcp_servers": {"servers": [site(url="http://127.0.0.1:9/other")]}}})
    assert await until(lambda: rig.clock.delays == [1.0, 2.0, 1.0] and rig.conn() is not old)
    assert len(rig.clock.waiting) == 1 and old.task.done() and old.state == "off"       # exactly one loop
    assert len(mcp_tasks()) == 1


async def test_a_settings_change_that_keeps_the_connection_keeps_the_retry(rig):
    rig.factory.script("site", then=FAIL)
    await rig.start([site()])
    assert await until(lambda: rig.clock.delays == [1.0])
    conn = rig.conn()
    rig.core.settings.update({"modules": {"mcp_servers": {"servers": [site(notes="a note")]}}})
    await quiet()
    assert rig.conn() is conn and rig.clock.delays == [1.0] and len(rig.clock.waiting) == 1
    assert conn.cfg.notes == "a note"


async def test_test_during_backoff_connects_at_once_and_ends_the_loop(rig):
    rig.factory.script("site", FAIL, None)
    await rig.start([site()])
    conn = rig.conn()
    assert await until(lambda: rig.clock.delays == [1.0])
    r = await rig.test_cmd()
    assert r["ok"] is True and r["state"] == "connected" and conn.state == "connected"
    await quiet()
    assert rig.clock.waiting == [] and mcp_tasks() == [] and conn.task.done()
    assert rig.factory.attempts["site"] == 2 and rig.clock.delays == [1.0]               # no 2nd sleep, no 3rd attempt
    assert "mcp_site_echo" in registry.tools


async def test_test_that_fails_during_backoff_leaves_exactly_one_loop(rig):
    rig.factory.script("site", then=FAIL)
    await rig.start([site()])
    assert await until(lambda: rig.clock.delays == [1.0])
    r = await rig.test_cmd()
    assert r["ok"] is False and WHY in r["error"]
    assert await until(lambda: rig.clock.delays == [1.0, 1.0] and len(rig.clock.waiting) == 1)
    assert len(mcp_tasks()) == 1 and rig.factory.attempts["site"] == 2
    await rig.clock.tick()                                       # and it carries on
    assert await until(lambda: rig.clock.delays == [1.0, 1.0, 2.0])


async def test_test_while_an_attempt_is_still_connecting_waits_for_it_then_ends_the_loop(rig):
    rig.factory.script("site", "hang", None)
    await rig.start([site()])
    conn = rig.conn()
    assert await until(lambda: conn.state == "connecting" and rig.factory.clients)           # the 1st attempt hangs
    r = asyncio.ensure_future(rig.test_cmd())
    await quiet()
    assert not r.done()                                          # the lock: the first attempt is still running
    conn.task.cancel()                                           # (it would end by its own timeout)
    res = await r
    assert res["ok"] is True and conn.state == "connected" and mcp_tasks() == []


async def test_test_racing_a_removal_does_not_connect_the_dropped_server(rig, monkeypatch):
    """Test during a backoff waits for the retry to end; if the server is removed meanwhile, that Test
    must not build a client (and register tools) for a conn that is gone."""
    monkeypatch.setattr(S, "CANCEL_AGAIN_S", 0.05)
    rig.factory.script("site", FAIL, None)                       # a 2nd attempt, if one is wrongly made, connects
    svc = await rig.start([local("site")])
    assert await until(lambda: rig.clock.delays == [1.0])
    old = rig.conn()
    rig.clock.stubborn = True                                    # the retry swallows the first cancel: a real wait
    t = asyncio.ensure_future(rig.test_cmd())
    assert await until(lambda: rig.clock.stubborn is False)      # ... Test is now parked in _stop_retry
    rig.core.settings.update({"modules": {"mcp_servers": {"servers": []}}})
    r = await asyncio.wait_for(t, 10)
    assert await until(lambda: "site" not in svc.conns and old.state == "off")
    await quiet()
    assert r["ok"] is False and svc.conns == {}
    assert rig.factory.attempts["site"] == 1 and all(c.closed for c in rig.factory.clients)
    assert old.client is None and old.state == "off" and old.registered == []
    assert "mcp_site_echo" not in registry.tools and mcp_tasks() == [] and rig.clock.waiting == []


async def test_set_token_style_connect_also_ends_the_loop(rig):
    rig.factory.script("site", FAIL, None)
    svc = await rig.start([site()])
    assert await until(lambda: rig.clock.delays == [1.0])
    assert await svc.ensure_connected(rig.conn(), force=True)
    await quiet()
    assert rig.conn().state == "connected" and rig.clock.waiting == [] and mcp_tasks() == []


async def test_reload_replaces_the_retry(rig):
    rig.factory.script("site", then=FAIL)
    await rig.start([site()])
    assert await until(lambda: rig.clock.delays == [1.0])
    first = rig.factory.clients[-1]
    await rig.core.hub.handlers["mcp_servers.reload"]({}, None)
    assert await until(lambda: rig.clock.delays == [1.0, 1.0])
    assert len(rig.clock.waiting) == 1 and len(mcp_tasks()) == 1 and first.closed


async def test_a_cancel_the_retry_swallows_does_not_hang_test_or_shutdown(rig, monkeypatch):
    """Python 3.11's wait_for can drop a cancel that arrives as its inner call finishes; the retry then
    sleeps on (up to 5 minutes). Ending it asks again until it is gone."""
    monkeypatch.setattr(S, "CANCEL_AGAIN_S", 0.05)
    rig.factory.script("site", FAIL, None, FAIL)
    svc = await rig.start([site()])
    assert await until(lambda: rig.clock.delays == [1.0])
    rig.clock.stubborn = True
    r = await asyncio.wait_for(rig.test_cmd(), 10)
    assert r["ok"] is True and rig.clock.waiting == [] and mcp_tasks() == []
    assert rig.factory.attempts["site"] == 2 and rig.clock.delays == [1.0]
    # shutdown too: the next server's retry sleeps and ignores the first cancel
    rig.factory.script("site", FAIL, FAIL)
    await svc._drop("site")
    await svc.sync()
    assert await until(lambda: rig.clock.delays == [1.0, 1.0])
    rig.clock.stubborn = True
    await asyncio.wait_for(svc.stop(), 10)
    assert rig.clock.waiting == [] and mcp_tasks() == []


async def test_two_settings_changes_in_a_row_while_connecting_still_close_the_first_client(rig):
    """The 2nd change cancels the sync that is dropping the old conn, mid-wait for its connect to end.
    The old client must be closed anyway (a real stdio server would otherwise be orphaned)."""
    rig.factory.script("site", "slow_cancel", None)
    svc = await rig.start([local("site")])
    old = rig.conn()
    assert await until(lambda: old.state == "connecting" and rig.factory.clients)
    first = rig.factory.clients[0]
    rig.core.settings.update({"modules": {"mcp_servers": {"servers": [local("site", args=[FAKE_STDIO, "--a"])]}}})
    assert await until(lambda: svc.conns.get("site") is not old)  # the 1st sync is dropping it (popped, cancel sent)
    assert not old.task.done() and not first.closed             # ... and waits for the connect to wind down
    rig.core.settings.update({"modules": {"mcp_servers": {"servers": [local("site", args=[FAKE_STDIO, "--b"])]}}})
    await quiet()                                                # the 2nd change cancels that sync mid-wait
    first.release.set()
    assert await until(lambda: first.closed and old.state == "off")
    assert old.client is None and old.registered == []
    assert await until(lambda: svc.conns["site"].state == "connected" and svc.conns["site"] is not old)
    assert len(rig.factory.clients) == 2 and rig.factory.clients[1].connected and not rig.factory.clients[1].closed
    await svc.stop()
    assert all(c.closed for c in rig.factory.clients) and mcp_tasks() == []


async def test_a_drop_waits_for_a_connect_in_progress_then_closes_its_client(rig):
    """Test (ensure_connected) is mid-connect with conn.lock held when the server is removed: the drop
    doesn't close a client that's being built; it waits for the lock, then closes what it made."""
    rig.factory.script("site", FAIL, "hang")                    # the Test's attempt hangs until released
    svc = await rig.start([site()])
    conn = rig.conn()
    assert await until(lambda: rig.clock.delays == [1.0])
    t = asyncio.ensure_future(rig.test_cmd())
    assert await until(lambda: len(rig.factory.clients) == 2 and conn.lock.locked())
    drop = asyncio.ensure_future(svc._drop("site"))
    await quiet()
    assert not drop.done()                                       # waiting for conn.lock: no deadlock below
    t.cancel()                                                   # the hung connect ends (it would time out)
    await asyncio.wait_for(drop, 10)
    with pytest.raises(asyncio.CancelledError):
        await t
    assert all(c.closed for c in rig.factory.clients) and conn.state == "off" and conn.client is None
    assert "site" not in svc.conns and mcp_tasks() == []


async def test_shutdown_ends_the_retry_and_leaves_no_task(rig):
    rig.factory.script("site", then=FAIL)
    rig.factory.script("other", then=FAIL)
    svc = await rig.start([local("site"), site("other")])
    assert await until(lambda: len(rig.clock.waiting) == 2)
    await svc.stop()
    assert rig.clock.waiting == [] and mcp_tasks() == [] and svc.conns == {}
    assert all(c.closed for c in rig.factory.clients)
    await quiet()
    assert rig.factory.attempts == {"site": 1, "other": 1}


async def test_shutdown_during_an_attempt_leaves_no_task_and_closes_the_client(rig):
    rig.factory.script("site", "hang")
    svc = await rig.start([local("site")])
    assert await until(lambda: rig.conn().state == "connecting" and rig.factory.clients)
    await svc.stop()
    assert mcp_tasks() == [] and rig.factory.clients[-1].closed


async def test_disabling_the_module_during_backoff_leaves_no_task(mini_core, manager_factory, monkeypatch):
    clock, factory = Clock(), Factory()
    factory.script("site", then=FAIL)
    orig = S.MCPServersService.__init__
    monkeypatch.setattr(S.MCPServersService, "__init__",
                        lambda self, core, client_factory=None, sleep=asyncio.sleep: orig(self, core, factory, clock.sleep))
    mini_core.settings.update({"modules": {"enabled": {"mcp_servers": True}, "mcp_servers": {"servers": [local("site")]}}})
    mm = manager_factory(mini_core, discover()["mcp_servers"])
    await mm.start()
    assert mm.is_running("mcp_servers"), mm.info("mcp_servers")
    assert await until(lambda: clock.delays == [1.0])
    st = mm.status_of("mcp_servers")
    assert st["led"] == "warn" and "0/1 connected" in st["text"]
    await mm.disable("mcp_servers")
    assert clock.waiting == [] and mcp_tasks() == [] and factory.clients[-1].closed
    await quiet()
    assert factory.attempts["site"] == 1


async def test_stdio_clients_are_closed_after_every_failed_attempt(rig):
    rig.factory.script("site", then=FAIL)
    await rig.start([local("site")])
    for n in range(1, 4):
        assert await until(lambda: len(rig.clock.waiting) == 1 and rig.factory.attempts["site"] == n)
        assert all(c.closed for c in rig.factory.clients)        # closed before the next try, not at the end
        await rig.clock.tick()


# --------------------------------------------------------------------------- integrations
class Selfish(Integration):
    id, name = "selfish_test", "Reconnects itself"
    needs_connection = False
    reconnects_itself = True


class Plain(Integration):
    id, name = "plain_test", "Relies on the service"


@pytest.fixture
def integ_found(monkeypatch):
    monkeypatch.setattr(integrations, "_found", {**integrations.discover(), "selfish_test": Selfish(),
                                                 "plain_test": Plain()})


def test_foobar_declares_that_it_reconnects_itself():
    assert integrations.get("foobar2000").reconnects_itself is True
    assert Integration.reconnects_itself is False


async def test_server_whose_integration_reconnects_itself_is_left_alone(rig, integ_found):
    rig.factory.script("site", then=FAIL)
    svc = await rig.start([site(integration="selfish_test")])
    conn = rig.conn()
    assert await until(lambda: conn.state == "error" and conn.task.done())
    await quiet()
    assert rig.clock.delays == [] and rig.factory.attempts["site"] == 1 and mcp_tasks() == []
    assert not conn.permanent and svc.infos()[0]["state"] == "error"
    # its own reconnect (ictx.connect -> ensure_connected) works as before: one attempt per call, no loop
    assert await svc.ensure_connected(conn) is False
    assert rig.factory.attempts["site"] == 2 and rig.clock.delays == [] and mcp_tasks() == []
    rig.factory.script("site")                                   # foobar2000 is back
    assert await svc.ensure_connected(conn) is True and conn.state == "connected"


async def test_test_on_a_server_that_reconnects_itself_does_not_start_a_loop(rig, integ_found):
    rig.factory.script("site", then=FAIL)
    await rig.start([site(integration="selfish_test")])
    assert await until(lambda: rig.conn().state == "error")
    r = await rig.test_cmd()
    assert r["ok"] is False and rig.clock.delays == [] and mcp_tasks() == []


async def test_other_integrations_are_retried_and_attach_once_connected(rig, integ_found):
    rig.factory.script("site", FAIL)
    await rig.start([site(integration="plain_test")])
    conn = rig.conn()
    assert await until(lambda: rig.clock.delays == [1.0])
    assert not conn.attached
    await rig.clock.tick()
    assert await until(lambda: conn.state == "connected" and conn.attached)


# --------------------------------------------------------------------------- real processes
def gone(pid) -> bool:
    import psutil
    try:
        p = psutil.Process(pid)
        return not p.is_running() or p.status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


async def test_real_stdio_server_that_exits_at_startup_is_retried_and_leaves_no_process(mini_core):
    clock = Clock()
    mini_core.settings.update({"modules": {"enabled": {"mcp_servers": True}, "mcp_servers": {"servers": [
        local("dies", args=[FAKE_STDIO, "--crash-on-start"])]}}})
    svc = S.MCPServersService(mini_core, sleep=clock.sleep)
    await svc.start()
    pids = []
    try:
        for n in (1, 2, 3):
            assert await real_until(lambda: len(clock.waiting) == 1 and len(clock.delays) == n), svc.conns["dies"].error
            conn = svc.conns["dies"]
            assert conn.state == "restarting" and "missing configuration" in conn.error
            assert conn.error.startswith(f"retrying in {S.BACKOFF_S[n - 1]:g} s - ")
            pids.append(conn.client.pid)
            assert gone(pids[-1])                                # closed after the failed attempt
            await clock.tick() if n < 3 else None
        assert len(set(pids)) == 3                               # a fresh process each time
    finally:
        await svc.stop()
    assert mcp_tasks() == [] and all(gone(p) for p in pids)


async def test_real_stdio_two_quick_settings_changes_leave_no_orphan_process(mini_core):
    """Real client and processes: settings changed twice back to back while the server is still starting.
    Every process that was launched is gone once the service stops (smoke test for the shielded drop;
    the deterministic version of the race is the fake-factory test above)."""
    mini_core.settings.update({"modules": {"enabled": {"mcp_servers": True}, "mcp_servers": {"servers": [local("site")]}}})
    svc = S.MCPServersService(mini_core, sleep=Clock().sleep)
    made: list = []
    real = svc._make_client
    svc._factory = lambda conn: made.append(real(conn)) or made[-1]
    await svc.start()
    try:
        for tag in ("--a", "--b"):
            await asyncio.sleep(0.05)
            mini_core.settings.update({"modules": {"mcp_servers": {"servers": [local("site", args=[FAKE_STDIO, tag])]}}})
        assert await real_until(lambda: svc.conns.get("site") is not None and svc.conns["site"].state == "connected"
                                and svc.conns["site"].client is made[-1])
        await asyncio.sleep(0.2)                                 # the older drops finish
        assert all(not c.connected for c in made[:-1]), [c.connected for c in made]
    finally:
        await svc.stop()
    pids = [c.pid for c in made if c.pid]
    assert pids and all(gone(p) for p in pids) and mcp_tasks() == []


async def test_a_secret_is_never_logged_or_shown_while_retrying(mini_core, keyring_store, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    keyring_store["svc_token"] = "tok-1234567890-secret"
    script = tmp_path / "leaky.py"
    script.write_text("import os, sys\nsys.stderr.write('fatal: token=' + os.environ['SERVICE_TOKEN'] + chr(10))\nsys.exit(1)\n",
                      encoding="utf-8")
    clock = Clock()
    mini_core.settings.update({"modules": {"enabled": {"mcp_servers": True}, "mcp_servers": {"servers": [
        {"name": "leaky", "transport": "stdio", "command": sys.executable, "args": [str(script)],
         "env": {"SERVICE_TOKEN": "secret:svc_token"}}]}}})
    svc = S.MCPServersService(mini_core, sleep=clock.sleep)
    await svc.start()
    try:
        assert await real_until(lambda: len(clock.delays) == 1)
        await clock.tick()
        assert await real_until(lambda: len(clock.delays) == 2)
        conn = svc.conns["leaky"]
        assert "fatal: token=" in conn.error
        assert "tok-1234567890-secret" not in conn.error and "tok-1234567890-secret" not in str(svc.infos())
        assert "tok-1234567890-secret" not in caplog.text
        assert len([r for r in caplog.records if "retry" in r.getMessage() and r.levelno == logging.INFO]) == 2
    finally:
        await svc.stop()
