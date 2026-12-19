"""
程序入口：启动本地网页控制台，并打开程序自己的原生窗口（左边控制台，右边内嵌 ChatGPT，见 desktop.py）。
原生窗口打不开时（比如电脑没装 WebView2），退回成一个由程序控制的 Edge 窗口（控制台、ChatGPT 各一个标签页）。
关掉窗口就退出程序；重复打开 exe 只会把已有的窗口切到前面，不会启动第二个实例。

线程：原生窗口必须在主线程（STA）里跑消息循环，所以控制台服务器和中继逻辑放在后台线程的 asyncio 里。
"""

import asyncio
import json
import logging
import os
import socket
import sys
import threading
import urllib.request
import webbrowser
from pathlib import Path

from aiohttp import web

from core import AppWindow, Bridge, CdpWindow

HOST = "127.0.0.1"
PORTS = range(18765, 18785)  # 依次尝试，避开被别的程序占用的端口
APP_ID = "gpt-qq-bridge"

if getattr(sys, "frozen", False):
    DATA_DIR = Path(sys.executable).resolve().parent / "data"
    RES_DIR = Path(sys._MEIPASS)
else:
    DATA_DIR = Path(__file__).resolve().parent.parent / "data"
    RES_DIR = Path(__file__).resolve().parent
DATA_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(filename=DATA_DIR / "app.log", level=logging.INFO, encoding="utf-8",
                    format="%(asctime)s %(message)s")

clients = set()
history = []  # 最近的日志，界面刷新后能看到


def emit(event):
    if event["type"] == "log":
        history.append(event)
        del history[:-300]
        logging.info("[%s] %s", event["level"], event["text"])
    data = json.dumps(event, ensure_ascii=False)
    for ws in list(clients):
        asyncio.ensure_future(ws.send_str(data))


bridge = Bridge(DATA_DIR, emit)  # bridge.window 在 main() 里按窗口模式设置
routes = web.RouteTableDef()


@routes.get("/")
async def index(_):
    return web.FileResponse(RES_DIR / "web" / "index.html")


@routes.get("/icon.png")
async def icon(_):
    return web.FileResponse(RES_DIR / "web" / "icon.png")


@routes.get("/napcat/qrcode")
async def napcat_qrcode(_):
    p = bridge.napcat_qr_path()
    if not p:
        return web.Response(status=404, text="还没有二维码")
    return web.FileResponse(p, headers={"Cache-Control": "no-store"})


@routes.post("/api/show_gpt")
async def show_gpt(_):
    if bridge.gpt and bridge.gpt.page and not bridge.gpt.page.is_closed():
        await bridge.gpt.page.bring_to_front()
        return web.json_response({"ok": True})
    return web.json_response({"error": "ChatGPT 标签页还没打开，先点“启动”"}, status=400)


@routes.post("/api/focus")
async def focus(_):
    if bridge.window:
        await bridge.window.focus_console()
    return web.json_response({"ok": True})


@routes.get("/ws")
async def ws_handler(request):
    ws = web.WebSocketResponse(heartbeat=30)
    await ws.prepare(request)
    clients.add(ws)
    await ws.send_str(json.dumps({**bridge.status(), "type": "init", "config": bridge.cfg,
                                  "sessions": bridge.sessions, "history": history,
                                  "napcat": bridge.napcat_lines, "napcat_webui": bridge.napcat_webui},
                                 ensure_ascii=False))
    try:
        async for _ in ws:
            pass
    finally:
        clients.discard(ws)
    return ws


@routes.post("/api/config")
async def save_config(request):
    bridge.save_config(await request.json())
    bridge.log("设置已保存" + ("，重新启动后生效" if bridge.running else ""), "ok")
    return web.json_response(bridge.cfg)


@routes.post("/api/start")
async def start(_):
    await bridge.start()
    return web.json_response({"ok": True})


@routes.post("/api/stop")
async def stop(_):
    await bridge.stop()
    return web.json_response({"ok": True})


@routes.post("/api/test")
async def test(request):
    text = (await request.json()).get("text", "").strip()
    if not text:
        return web.json_response({"error": "内容为空"}, status=400)
    try:
        answer = await asyncio.wait_for(bridge.test_ask(text), bridge.cfg["reply_timeout"] + 120)
        return web.json_response({"answer": answer})
    except Exception as e:
        return web.json_response({"error": str(e) or "超时"}, status=400)


@routes.post("/api/reset")
async def reset(request):
    bridge.reset_session((await request.json()).get("key"))
    return web.json_response({"ok": True})


@routes.post("/api/quit")
async def quit_app(request):
    async def shutdown():
        await asyncio.sleep(0.3)
        await bridge.shutdown()
        request.app["stop_event"].set()
    asyncio.create_task(shutdown())
    return web.json_response({"ok": True})


@routes.get("/api/ping")
async def ping(_):
    return web.json_response({"app": APP_ID})


def pick_port():
    """返回 (端口, 是否已有本程序在运行)。"""
    for port in PORTS:
        with socket.socket() as s:
            s.settimeout(0.3)
            if s.connect_ex((HOST, port)) != 0:
                return port, False
        try:
            with urllib.request.urlopen(f"http://{HOST}:{port}/api/ping", timeout=1) as r:
                if json.load(r).get("app") == APP_ID:
                    return port, True
        except Exception:
            pass
    raise RuntimeError("找不到可用端口")


class Runtime:
    """在后台线程和主线程（原生窗口）之间传递状态。"""
    loop = None
    stop_event = None
    server_ready = threading.Event()
    window_mode = None          # "native" 或 "browser"
    mode_decided = threading.Event()


async def main(port, shell, cdp_port):
    url = f"http://{HOST}:{port}/"
    app = web.Application()
    app.add_routes(routes)
    Runtime.loop = asyncio.get_running_loop()
    Runtime.stop_event = asyncio.Event()
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, HOST, port).start()
    logging.info("控制台已启动 %s", url)
    Runtime.server_ready.set()
    await asyncio.to_thread(Runtime.mode_decided.wait)

    try:
        if Runtime.window_mode == "native":
            bridge.window = CdpWindow(cdp_port, url, shell, bridge.log)
            await bridge.window.open()
        else:  # 兜底：由程序控制的 Edge 窗口，关掉它 = 退出程序
            bridge.window = AppWindow(DATA_DIR / "browser_profile", bridge.log)
            await bridge.window.open(url, bridge.cfg["browser_channel"], on_close=Runtime.stop_event.set)
    except Exception as e:
        logging.exception("程序窗口打开失败")
        bridge.log(f"程序窗口打开失败（{str(e).splitlines()[0]}），改用系统浏览器打开控制台", "error")
        webbrowser.open(url)
    if bridge.cfg["auto_start"] and bridge.window and bridge.window.ctx:
        await bridge.start()
    try:
        await Runtime.stop_event.wait()
    finally:
        await bridge.shutdown()
        if bridge.window:
            await bridge.window.close()
        # 先断开控制台页面的 websocket，否则 cleanup 会一直等它
        for ws in list(clients):
            await ws.close()
        try:
            await asyncio.wait_for(runner.cleanup(), 5)
        finally:
            os._exit(0)


if __name__ == "__main__":
    port, running = pick_port()
    if running:  # 已经开着：把那个窗口切到前面就行
        try:
            urllib.request.urlopen(urllib.request.Request(f"http://{HOST}:{port}/api/focus", method="POST"), timeout=10)
        except Exception:
            webbrowser.open(f"http://{HOST}:{port}/")
        sys.exit(0)

    shell, cdp_port = None, None
    try:
        import desktop
        cdp_port = desktop.free_port()
        shell = desktop.Shell(f"http://{HOST}:{port}/", bridge.cfg["chatgpt_url"], DATA_DIR / "webview_profile",
                              cdp_port, str(RES_DIR / "web" / "app.ico"), on_closed=lambda: None)
    except Exception:
        logging.exception("原生窗口组件加载失败，改用浏览器窗口")

    threading.Thread(target=lambda: asyncio.run(main(port, shell, cdp_port)), daemon=True).start()
    Runtime.server_ready.wait()
    if not shell:
        Runtime.window_mode = "browser"
        Runtime.mode_decided.set()
        threading.Event().wait()  # 浏览器窗口模式：主线程没事做，退出由后台线程 os._exit 完成

    # 原生窗口关掉 = 退出程序
    shell.on_closed = lambda: Runtime.loop.call_soon_threadsafe(Runtime.stop_event.set)
    Runtime.window_mode = "native"
    Runtime.mode_decided.set()
    try:
        shell.run()  # 阻塞到窗口关闭
    except Exception:
        logging.exception("原生窗口运行出错")
        Runtime.loop.call_soon_threadsafe(Runtime.stop_event.set)
    threading.Event().wait(30)  # 等后台线程收尾后 os._exit
    os._exit(0)
