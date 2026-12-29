"""Local loopback HTTP/WebSocket RPC bridge with token handshake."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import secrets
from typing import Any

from aiohttp import web, WSMsgType

from .integrations import APP_VERSION
from .ip_source import parse_user_list
from .orchestrator import Orchestrator


class Bridge:
    def __init__(self, orch: Orchestrator, ui_dir: Path, token: str | None = None,
                 default_export_dir: Path | None = None):
        self.orch = orch
        self.ui_dir = Path(ui_dir)
        self.default_export_dir = default_export_dir
        self.token = token or secrets.token_urlsafe(24)
        self.port = 0
        self.runner: web.AppRunner | None = None
        self.app = web.Application(middlewares=[self._log_middleware])
        self.app.router.add_get("/", self._index)
        self.app.router.add_get("/ws", self._websocket)
        self.app.router.add_get("/{name}", self._static)

    async def start(self) -> int:
        self.runner = web.AppRunner(self.app, access_log=None)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0, reuse_address=True)
        await site.start()
        sockets = site._server.sockets
        self.port = sockets[0].getsockname()[1] if sockets else 0
        return self.port

    @web.middleware
    async def _log_middleware(self, request: web.Request, handler):
        import logging
        lg = logging.getLogger("cfvantage")
        lg.info("HTTP %s %s", request.method, request.path)
        try:
            resp = await handler(request)
            lg.info("HTTP %s %s -> %s", request.method, request.path, resp.status)
            return resp
        except web.HTTPException as exc:
            lg.info("HTTP %s %s -> %s", request.method, request.path, exc.status)
            raise

    async def stop(self) -> None:
        if self.runner:
            await self.runner.cleanup()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/?token={self.token}"

    def _check_token(self, request: web.Request) -> bool:
        return (request.query.get("token") or request.headers.get("X-CFVantage-Token") or "") == self.token

    async def _index(self, request: web.Request) -> web.Response:
        if not self._check_token(request):
            return web.Response(status=403, text="禁止访问：缺少有效的本机会话令牌", content_type="text/plain", charset="utf-8")
        path = self.ui_dir / "index.html"
        return web.Response(body=path.read_bytes(), content_type="text/html", charset="utf-8")

    async def _static(self, request: web.Request) -> web.Response:
        # Static CSS/JS contain no user data; only '/' and '/ws' require the session token.
        name = request.match_info.get("name", "")
        if not name or "/" in name or "\\" in name or ".." in name:
            return web.Response(status=404, text="Not found")
        path = self.ui_dir / name
        if not path.exists() or not path.is_file():
            return web.Response(status=404, text="Not found")
        ctype = "text/css" if name.endswith(".css") else (
            "application/javascript" if name.endswith(".js") else (
                "image/png" if name.endswith(".png") else (
                    "image/x-icon" if name.endswith(".ico") else "application/octet-stream"
                )
            )
        )
        return web.Response(body=path.read_bytes(), content_type=ctype, charset="utf-8")

    async def _websocket(self, request: web.Request) -> web.WebSocketResponse:
        if not self._check_token(request):
            await request.prepare(status=403)
            return web.WebSocketResponse()
        ws = web.WebSocketResponse(max_msg_size=8 * 1024 * 1024)
        await ws.prepare(request)
        queue = self.orch.events.subscribe()

        async def sender():
            try:
                while True:
                    payload = await queue.get()
                    await ws.send_json(payload, dumps=lambda o: json.dumps(o, ensure_ascii=False, separators=(",", ":")))
            except Exception:
                pass

        sender_task = asyncio.create_task(sender())
        try:
            await ws.send_json({"type": "bootstrap", "data": await self._bootstrap()})
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    req = json.loads(msg.data)
                except json.JSONDecodeError:
                    await ws.send_json({"id": None, "ok": False, "error": "请求格式错误"})
                    continue
                cid = req.get("id")
                cmd = str(req.get("command") or "")
                params = req.get("params") or {}
                try:
                    result = await self.dispatch(cmd, params)
                    await ws.send_json({"id": cid, "ok": True, "result": result},
                                       dumps=lambda o: json.dumps(o, ensure_ascii=False, separators=(",", ":")))
                except Exception as exc:
                    await ws.send_json({"id": cid, "ok": False, "error": f"{type(exc).__name__}: {exc}"},
                                       dumps=lambda o: json.dumps(o, ensure_ascii=False))
        finally:
            self.orch.events.unsubscribe(queue)
            sender_task.cancel()

        return ws

    async def _bootstrap(self) -> dict[str, Any]:
        return {
            "version": APP_VERSION,
            "config": self.orch.config.data,
            "snapshot": self.orch.get_snapshot(),
            "results": self.orch.get_results(),
            "speed_status": self.orch.speed_statuses,
            "env": self.orch.env,
            "history": self.orch.storage.get_recent_tasks(10),
            "recovery_note": self.orch.config.recovery_note,
        }

    async def dispatch(self, command: str, params: dict) -> Any:
        o = self.orch
        cfg = o.config
        if command == "get_bootstrap":
            return await self._bootstrap()
        if command == "get_config":
            return cfg.data
        if command == "update_config":
            return cfg.update(params)
        if command == "reset_config":
            return cfg.reset()
        if command == "start_official":
            return await o.start_official(params)
        if command == "parse_nsb_preview":
            targets, stats = parse_user_list(
                str(params.get("content") or ""),
                int(params.get("fallback_port", cfg.data["nsb"]["fallback_port"])),
                bool(params.get("tls", cfg.data["nsb"]["tls"])),
            )
            stats["samples"] = [f"{t.ip}:{t.port}" for t in targets[:5]]
            return stats
        if command == "start_nsb":
            return await o.start_nsb(params)
        if command == "nsb_speed":
            return await o.nsb_speed(params)
        if command == "select_datacenter":
            return await o.select_datacenter(params)
        if command == "run_speed_single":
            return await o.run_speed(dict(params, ip=params.get("ip", "")))
        if command == "run_speed_batch":
            return await o.run_speed(params)
        if command == "reverify":
            return await o.reverify(params)
        if command == "cancel_task":
            return {"cancelled": o.cancel()}
        if command == "get_snapshot":
            return o.get_snapshot()
        if command == "get_results":
            return o.get_results(params.get("view_spec"), params.get("stage"))
        if command == "export_results":
            return o.export_results(params.get("export_spec"), self.default_export_dir)
        if command == "get_speed_status":
            return await o.refresh_speed_sources()
        if command == "verify_speed_source":
            ok, msg = await o.verify_speed_source(str(params.get("url") or ""))
            return {"ok": ok, "message": msg}
        if command == "add_speed_source":
            ok, msg = await o.add_speed_source(str(params.get("url") or ""))
            return {"ok": ok, "message": msg, "speed_status": o.speed_statuses}
        if command == "remove_speed_source":
            ok, msg = await o.remove_speed_source(str(params.get("url") or ""))
            return {"ok": ok, "message": msg, "speed_status": o.speed_statuses}
        if command == "run_diagnostics":
            return await o.diagnostics()
        raise ValueError("未知命令：" + command)
