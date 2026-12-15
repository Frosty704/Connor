"""aiohttp server: WebSocket hub endpoint + token-protected file serving."""
from __future__ import annotations

import asyncio
import json
import logging
import mimetypes

from aiohttp import WSMsgType, web

from . import __version__, paths
from .hub import Client, Hub

log = logging.getLogger(__name__)
_tasks: set[asyncio.Task] = set()


def build_app(hub: Hub, token: str, core) -> web.Application:
    app = web.Application(client_max_size=64 * 1024 * 1024)

    def _authorized(request: web.Request) -> bool:
        return request.query.get("token") == token

    async def ws_handler(request: web.Request):
        if not _authorized(request):
            raise web.HTTPUnauthorized()
        role = request.query.get("role", "ui")
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=64 * 1024 * 1024)
        await ws.prepare(request)
        client = Client(ws=ws, role=role)
        hub.clients.add(client)
        log.info("client %s connected (role=%s)", client.id, role)
        try:
            if role != "vrframes":
                await client.send({"type": "hello", "data": {
                    "client_id": client.id,
                    "version": __version__,
                    "state": hub.state,
                    "settings": core.settings.s.model_dump(),
                    "service_errors": core.service_errors,
                    "modules": core.modules.list() if getattr(core, "modules", None) else [],
                }})
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    try:
                        data = json.loads(msg.data)
                    except ValueError:
                        continue
                    # don't block the socket reader on slow commands
                    task = asyncio.get_running_loop().create_task(hub.dispatch(client, data))
                    _tasks.add(task)
                    task.add_done_callback(_tasks.discard)
                elif msg.type == WSMsgType.BINARY:
                    await hub.dispatch_frame(msg.data)
                elif msg.type == WSMsgType.ERROR:
                    log.warning("ws error: %s", ws.exception())
        finally:
            hub.clients.discard(client)
            log.info("client %s disconnected", client.id)
        return ws

    async def files_handler(request: web.Request):
        if not _authorized(request):
            raise web.HTTPUnauthorized()
        rel = request.match_info["path"]
        target = (paths.DATA / rel).resolve()
        if paths.DATA.resolve() not in target.parents or not target.is_file():
            raise web.HTTPNotFound()
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        return web.FileResponse(target, headers={"Content-Type": ctype,
                                                 "Access-Control-Allow-Origin": "*"})

    async def health(_request):
        return web.json_response({"ok": True, "services": list(core.services),
                                  "errors": core.service_errors})

    async def module_ui_handler(request: web.Request):
        """A user module's ui.js (Connor/modules/<id>/<manifest ui>), only for installed user
        modules, only with the token. Loaded by the renderer with import()."""
        if not _authorized(request):
            raise web.HTTPUnauthorized()
        mm = getattr(core, "modules", None)
        f = mm.ui_file(request.match_info["id"]) if mm is not None else None
        if f is None:
            raise web.HTTPNotFound()
        return web.FileResponse(f, headers={"Content-Type": "text/javascript; charset=utf-8",
                                            "Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"})

    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/files/{path:.+}", files_handler)
    app.router.add_get("/modules/{id:[a-z][a-z0-9_]{1,31}}/ui.js", module_ui_handler)
    app.router.add_get("/health", health)
    return app
