"""Sign in with OpenRouter: OAuth PKCE, ending with a normal key in Credential Manager.

openrouter.ai/docs/guides/overview/auth/oauth: send the system browser to /auth with a code challenge
and a localhost callback on any port; the browser comes back with a code; the code and the verifier buy
a user-controlled API key from /api/v1/auth/keys.

The callback is a one-off listener on a port the system picks, not Connor's own server: nothing but this
sign-in is on that port, it only answers on loopback, the state value has to match, and it closes as
soon as the sign-in ends. The verifier and the code are never logged.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import secrets as pysecrets
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, urlencode, urlsplit

from . import llm, secrets

log = logging.getLogger(__name__)

AUTH_URL = "https://openrouter.ai/auth"
EXCHANGE_URL = "https://openrouter.ai/api/v1/auth/keys"
KEY_NAME = "openrouter_api_key"
TIMEOUT_S = 300.0

_PAGE = ("<!doctype html><meta charset=utf-8><title>Connor</title>"
         "<body style='background:#0b120b;color:#b6e3b6;font:14px Tahoma,sans-serif;padding:32px'>"
         "<h3 style='color:#7fd67f'>{title}</h3><p>{body}</p></body>")


def pkce_pair() -> tuple[str, str]:
    verifier = pysecrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def open_browser(url: str) -> None:
    """The user's own browser. Tests replace this."""
    import webbrowser
    webbrowser.open(url)


async def exchange_code(code: str, verifier: str) -> tuple[int, Any]:
    """(status, body). Tests replace this."""
    import aiohttp
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
        async with session.post(EXCHANGE_URL, json={"code": code, "code_verifier": verifier,
                                                    "code_challenge_method": "S256"}) as r:
            try:
                return r.status, await r.json(content_type=None)
            except ValueError:
                return r.status, None


class SignIn:
    """One sign-in at a time. `done` gets {ok, error} once, whatever ends it."""

    def __init__(self, done: Callable[[dict], Awaitable[None]]):
        self._done = done
        self._servers: list[asyncio.AbstractServer] = []
        self._task: asyncio.Task | None = None
        self._code: asyncio.Future | None = None
        self._state = ""
        self._verifier = ""
        self.url = ""
        self.port = 0

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self, timeout: float = TIMEOUT_S) -> str:
        if self.running:
            await self.cancel()
        self._verifier, challenge = pkce_pair()
        self._state = pysecrets.token_urlsafe(24)
        self._code = asyncio.get_running_loop().create_future()
        await self._listen()
        self.url = AUTH_URL + "?" + urlencode({
            "callback_url": f"http://localhost:{self.port}/callback", "code_challenge": challenge,
            "code_challenge_method": "S256", "key_label": "Connor", "state": self._state})
        self._task = asyncio.create_task(self._wait(timeout), name="openrouter-sign-in")
        try:
            await asyncio.to_thread(open_browser, self.url)
        except Exception as e:  # noqa: BLE001 - the Keys tab shows the link as well
            log.warning("could not open the browser: %s", type(e).__name__)
        return self.url

    async def cancel(self) -> None:
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        await self._close()

    async def _listen(self) -> None:
        # the browser may try either loopback address for "localhost": the same port on both
        server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self._servers = [server]
        self.port = server.sockets[0].getsockname()[1]
        try:
            self._servers.append(await asyncio.start_server(self._handle, "::1", self.port))
        except OSError:
            pass

    async def _close(self) -> None:
        servers, self._servers = self._servers, []
        for s in servers:
            s.close()
        for s in servers:
            try:
                await asyncio.wait_for(s.wait_closed(), 1)
            except (asyncio.TimeoutError, OSError):
                pass

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Just enough HTTP for one GET. The answer depends on nothing but a matching state."""
        title, body, status = "Nothing to do here", "This address only answers Connor's sign-in.", "404 Not Found"
        try:
            line = await asyncio.wait_for(reader.readline(), 10)
            while (await asyncio.wait_for(reader.readline(), 10)).strip():
                pass                                 # the headers aren't used
            parts = line.decode("latin-1").split()
            if len(parts) >= 2 and parts[0] == "GET":
                url = urlsplit(parts[1])
                q = parse_qs(url.query)
                one = lambda k: (q.get(k) or [""])[0]   # noqa: E731
                if url.path == "/callback" and self._code is not None and not self._code.done():
                    if one("code") and pysecrets.compare_digest(one("state").encode(), self._state.encode()):
                        self._code.set_result(one("code"))
                        title, body, status = "Signed in", "You can close this window and go back to Connor.", "200 OK"
                    elif one("error") and not one("code"):
                        self._code.set_exception(PermissionError())
                        title, body, status = "Not signed in", "OpenRouter didn't grant access. You can close this window.", "200 OK"
                    else:
                        title, body, status = "Not signed in", "That sign-in link didn't match. Try again from Connor.", "400 Bad Request"
            page = _PAGE.format(title=title, body=body).encode("utf-8")
            writer.write(f"HTTP/1.1 {status}\r\nContent-Type: text/html; charset=utf-8\r\n"
                         f"Content-Length: {len(page)}\r\nConnection: close\r\n\r\n".encode("ascii") + page)
            await writer.drain()
        except (asyncio.TimeoutError, ConnectionError, OSError):
            pass
        finally:
            writer.close()

    async def _wait(self, timeout: float) -> None:
        result = {"ok": False, "error": "Sign-in failed."}
        cancelled = False
        try:
            code = await asyncio.wait_for(self._code, timeout)
            status, body = await exchange_code(code, self._verifier)
            key = body.get("key") if isinstance(body, dict) else None
            if status == 200 and key:
                llm.remember_key(key)
                await asyncio.to_thread(secrets.set, KEY_NAME, key)
                result = {"ok": True, "error": ""}
            else:
                result = {"ok": False, "error": f"OpenRouter refused the sign-in ({status}). Try again."}
        except asyncio.TimeoutError:
            result = {"ok": False, "error": "The sign-in timed out. Try again."}
        except PermissionError:
            result = {"ok": False, "error": "OpenRouter didn't grant access."}
        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception as e:  # noqa: BLE001 - network: the type says enough, and can't hold the code
            log.warning("OpenRouter sign-in failed: %s", type(e).__name__)
            result = {"ok": False, "error": "I can't reach OpenRouter right now."}
        finally:
            await self._close()
            self._verifier = ""
            if not cancelled:
                await self._done(result)
