"""stdio MCP transport (connor/mcp_client.py) and process ownership (connor/winproc.py) against
a real child process: tests/modules/fake_stdio_mcp.py."""
from __future__ import annotations

import asyncio
import logging
import sys
import time
from pathlib import Path

import psutil
import pytest

from connor import winproc
from connor.mcp_client import MCPClient, MCPNotRunning, MCPToolError, redact

FAKE = str(Path(__file__).with_name("fake_stdio_mcp.py"))
WIN = sys.platform == "win32"


def client(*extra, **kw) -> MCPClient:
    kw.setdefault("env", winproc.child_env())
    return MCPClient(transport="stdio", command=[sys.executable, FAKE, *extra], label="fake", **kw)


def alive(pid: int) -> bool:
    try:
        p = psutil.Process(pid)
        return p.is_running() and p.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


async def gone(pid: int, s: float = 5.0) -> bool:
    end = time.monotonic() + s
    while time.monotonic() < end:
        if not alive(pid):
            return True
        await asyncio.sleep(0.05)
    return not alive(pid)


async def test_handshake_list_and_call():
    c = client()
    try:
        tools = await c.list_tools()
        assert [t["name"] for t in tools][:3] == ["echo", "env", "crash"]
        assert c.mode == "stdio" and c.connected and c.server_info["name"] == "fake-stdio"
        assert (await c.call_tool("echo", {"text": "héllo"})).text == "héllo"
        assert len((await c.call_tool("big", {"n": 400_000})).text) == 400_000    # one long line
        with pytest.raises(MCPToolError):
            await c.request("tools/call", {"name": "nope", "arguments": {}})
    finally:
        await c.close()


async def test_crash_reports_exit_and_next_call_restarts():
    exits = []
    c = client(on_exit=lambda code, why: exits.append((code, why)))
    try:
        await c.connect()
        first = c.pid
        with pytest.raises(MCPNotRunning, match="exit code 3"):
            await c.call_tool("crash", {})
        for _ in range(100):
            if exits:
                break
            await asyncio.sleep(0.02)
        assert exits and exits[0][0] == 3 and "crashing on purpose" in exits[0][1]
        assert not c.connected
        assert (await c.call_tool("echo", {"text": "back"})).text == "back"
        assert c.pid != first
    finally:
        await c.close()


async def test_start_failure_carries_the_reason():
    c = client("--crash-on-start")
    with pytest.raises(MCPNotRunning, match="missing configuration"):
        await c.connect()
    await c.close()


async def test_clean_stop_closes_stdin_and_reports_no_crash():
    exits = []
    c = client(on_exit=lambda *a: exits.append(a))
    await c.connect()
    pid = c.pid
    t0 = time.monotonic()
    await c.close()
    assert await gone(pid) and time.monotonic() - t0 < 3       # exited on stdin EOF, no terminate needed
    await asyncio.sleep(0.1)
    assert exits == []


async def test_stop_terminates_a_server_that_ignores_eof(monkeypatch):
    import connor.mcp_client as M
    monkeypatch.setattr(M, "STOP_GRACE_S", 0.3)
    c = client("--ignore-eof")
    await c.connect()
    pid = c.pid
    await c.close()
    assert await gone(pid)


@pytest.mark.skipif(not WIN, reason="job objects are Windows-only")
async def test_no_orphans_grandchild_dies_with_the_job():
    c = client()
    await c.connect()
    kid = int((await c.call_tool("child", {})).text)
    assert alive(kid)
    await c.close()                                  # server exits on EOF; closing the job ends the rest
    assert await gone(kid)


@pytest.mark.skipif(not WIN, reason="job objects are Windows-only")
async def test_job_close_alone_kills_the_tree():
    """What happens when the core dies: Windows closes the job handle -> everything inside dies."""
    c = client("--ignore-eof")
    await c.connect()
    pid = c.pid
    kid = int((await c.call_tool("child", {})).text)
    c._job.close()
    assert await gone(pid) and await gone(kid)
    await c.close()


async def test_stderr_is_redacted_rate_limited_and_debug_only(caplog):
    caplog.set_level(logging.DEBUG, logger="connor.mcp_client")
    secret = "s3cr3t-value-for-test"
    c = client("--echo-env", "SERVICE_KEY", env=winproc.child_env({"SERVICE_KEY": secret}),
               redact_values=[secret])
    try:
        await c.connect()
        assert (await c.call_tool("env", {"name": "SERVICE_KEY"})).text == secret   # the child got it
        await c.call_tool("spam", {})
        await asyncio.sleep(0.5)
    finally:
        await c.close()
    text = caplog.text
    assert secret not in text and "SERVICE_KEY=[secret]" in text
    assert "abcdef0123456789abcdef" not in text and "zz99yy88xx77ww66" not in text
    stderr = [r for r in caplog.records if "stderr:" in r.getMessage()]
    assert stderr and all(r.levelno == logging.DEBUG for r in stderr)
    assert len(stderr) <= 21                          # 20 per window (+ the "not shown" note)


def test_redact_shapes():
    assert redact("Authorization: Bearer abcdef0123456789") == "Authorization: Bearer [redacted]"
    assert redact("token=abc123456 next") == "token=[redacted] next"
    assert "AAAAAAAAAAAA" not in redact("key sk-ant-api03-AAAAAAAAAAAA")
    assert redact("pw is hunter22pass ok", ["hunter22pass"]) == "pw is [secret] ok"
    assert redact('{"apiKey": "q1w2e3r4t5"}') == '{"apiKey": "[redacted]"}'
    assert redact("server password Ab3dE6gH9jK1") == "server password [redacted]"
    plain = r"listening on http://127.0.0.1:4097 in C:\Users\x\server.js"
    assert redact(plain) == plain


def test_child_env_drops_connor_and_credentials(monkeypatch):
    monkeypatch.setenv("CONNOR_TOKEN", "x")
    monkeypatch.setenv("SOME_API_KEY", "y")
    monkeypatch.setenv("HARMLESS_SETTING", "z")
    env = winproc.child_env({"GIVEN_TOKEN": "w"})
    assert "CONNOR_TOKEN" not in env and "SOME_API_KEY" not in env
    assert env["HARMLESS_SETTING"] == "z" and env["GIVEN_TOKEN"] == "w"


def test_resolve_command(tmp_path):
    with pytest.raises(ValueError, match="PowerShell"):
        winproc.resolve_command("C:/tools/start.ps1")
    with pytest.raises(FileNotFoundError):
        winproc.resolve_command("surely-not-a-program-xyz")
    with pytest.raises(ValueError):
        winproc.resolve_command("")
    assert winproc.resolve_command(sys.executable, ["-V"]) == [sys.executable, "-V"]


@pytest.mark.skipif(not WIN, reason="cmd shims are Windows-only")
def test_npm_cmd_shims_are_unwrapped(tmp_path):
    (tmp_path / "node_modules" / "tool" / "bin").mkdir(parents=True)
    script = tmp_path / "node_modules" / "tool" / "bin" / "cli.js"
    script.write_text("// cli", encoding="utf-8")
    (tmp_path / "node.exe").write_bytes(b"")
    shim = tmp_path / "tool.cmd"
    shim.write_text('@ECHO off\r\nGOTO start\r\n:start\r\n"%_prog%"  "%dp0%\\node_modules\\tool\\bin\\cli.js" %*\r\n',
                    encoding="utf-8")
    assert winproc.resolve_command(str(shim), ["--x"]) == [str(tmp_path / "node.exe"), str(script), "--x"]
    plain = tmp_path / "run.cmd"
    plain.write_text("@echo hi\r\n", encoding="utf-8")
    assert winproc.resolve_command(str(plain), ["ok"]) == [str(plain), "ok"]
    with pytest.raises(ValueError, match="batch file"):
        winproc.resolve_command(str(plain), ["a&b"])
