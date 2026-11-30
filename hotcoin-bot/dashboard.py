"""本地看盘界面：机器人运行时在 http://127.0.0.1:8766 提供网页，只监听本机。"""

import asyncio
import json
from collections import deque
from pathlib import Path

from aiohttp import web, WSMsgType

STATIC = Path(__file__).resolve().parent / "static"


class Dashboard:
    def __init__(self, bot, host="127.0.0.1", port=8766):
        self.bot, self.host, self.port = bot, host, port
        self.clients: set[asyncio.Queue] = set()
        self.runner = None
        self.history = deque(maxlen=300)  # 新打开页面时补发最近的事件
        bot.listeners.append(self.broadcast)
        bot.log.listeners.append(self.broadcast)

    def broadcast(self, msg):
        if msg.get("type") == "event":
            self.history.append(msg)
        for q in list(self.clients):
            if msg.get("type") == "state":
                # 状态快照只保留最新一份，避免慢客户端堆积
                while q.qsize() > 50:
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        break
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                pass

    async def index(self, _):
        return web.FileResponse(STATIC / "dashboard.html")

    async def state(self, _):
        return web.json_response(self.bot.snapshot())

    async def bars(self, req):
        try:
            step = int(req.query.get("step", "0")) or None
        except ValueError:
            step = None
        return web.json_response(self.bot.get_bars(req.query.get("sym", ""), step))

    async def control(self, req):
        try:
            body = await req.json()
        except json.JSONDecodeError:
            return web.json_response({"ok": False}, status=400)
        ok = self.bot.control(body.get("action", ""))
        return web.json_response({"ok": ok}, status=200 if ok else 400)

    async def ws(self, req):
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(req)
        q: asyncio.Queue = asyncio.Queue(maxsize=5000)
        self.clients.add(q)
        for ev in list(self.history):
            await ws.send_str(json.dumps(ev, ensure_ascii=False, default=str))
        await ws.send_json({"type": "state", **self.bot.snapshot()})

        async def reader():
            async for m in ws:
                if m.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                    break

        rt = asyncio.create_task(reader())
        try:
            while not ws.closed and not rt.done():
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=5)
                except asyncio.TimeoutError:
                    continue
                await ws.send_str(json.dumps(msg, ensure_ascii=False, default=str))
        except (ConnectionResetError, RuntimeError):
            pass
        finally:
            self.clients.discard(q)
            rt.cancel()
        return ws

    async def start(self):
        app = web.Application()
        app.router.add_get("/", self.index)
        app.router.add_get("/api/state", self.state)
        app.router.add_get("/api/bars", self.bars)
        app.router.add_post("/api/control", self.control)
        app.router.add_get("/ws", self.ws)
        app.router.add_static("/static", STATIC)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        await web.TCPSite(self.runner, self.host, self.port).start()
        print(f"看盘界面: http://{self.host}:{self.port}", flush=True)

    async def stop(self):
        if self.runner:
            await self.runner.cleanup()
