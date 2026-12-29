"""CFVantage 优选工作台 — entry point (GUI desktop window + browser fallback)."""
from __future__ import annotations

import argparse
import asyncio
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import shutil
import sys
import threading
import traceback
import webbrowser

import webview

from core.bridge import Bridge
from core.config import ConfigManager
from core.orchestrator import Orchestrator
from core.storage import Storage


def resource_dir() -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))


def app_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".cfvantage")
    return Path(base) / "CFVantage"


def migrate_legacy_app_dir(target: Path) -> None:
    """First run of CFVantage: carry over config/cache/database from the old CFProbe folder."""
    if (target / "config.json").exists():
        return
    legacy = target.parent / "CFProbe"
    if not legacy.is_dir():
        return
    target.mkdir(parents=True, exist_ok=True)
    for item in legacy.iterdir():
        if item.name.startswith("app.log"):
            continue
        dest = target / item.name
        try:
            if item.is_dir():
                shutil.copytree(item, dest, dirs_exist_ok=True)
            elif not dest.exists():
                shutil.copy2(item, dest)
        except OSError:
            pass


def default_export_dir() -> Path:
    """Program root directory: EXE folder when frozen, project root otherwise."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def setup_logging(directory: Path) -> logging.Logger:
    directory.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("cfvantage")
    logger.setLevel(logging.INFO)
    handler = RotatingFileHandler(directory / "app.log", maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(message)s"))
    logger.addHandler(handler)
    pyw = logging.getLogger("pywebview")
    pyw.setLevel(logging.WARNING)
    pyw.addHandler(handler)
    return logger


class NativeDialogs:
    """Exposed to the UI as window.pywebview.api for native file dialogs."""

    def __init__(self, runtime: "Runtime"):
        self.runtime = runtime

    def choose_export_path(self) -> str:
        try:
            win = webview.windows[0]
            fmt = str(self.runtime.config.data["ui"].get("last_export_format", "csv")).lower()
            filename = "cfvantage_results." + ("txt" if fmt == "txt" else "csv")
            result = win.create_file_dialog(
                webview.SAVE_DIALOG,
                directory=str(self.runtime.export_dir),
                save_filename=filename,
                file_types=("CSV 文件 (*.csv)", "TXT 文件 (*.txt)", "所有文件 (*.*)"),
            )
            if result and result[0]:
                return str(result[0])
        except Exception as exc:
            self.runtime.logger.warning("Save dialog failed: %s", exc)
        return ""


class Runtime:
    def __init__(self):
        self.base = resource_dir()
        self.app = app_dir()
        migrate_legacy_app_dir(self.app)
        self.app.mkdir(parents=True, exist_ok=True)
        self.cache = self.app / "cache"
        self.cache.mkdir(parents=True, exist_ok=True)
        self.export_dir = default_export_dir()
        self.logger = setup_logging(self.app)
        self.config = ConfigManager(self.app)
        self.config.load()
        self.storage = Storage(self.app)
        self.orch = Orchestrator(self.base / "data", self.cache, self.config, self.storage)
        self.bridge = Bridge(self.orch, self.base / "ui", default_export_dir=self.export_dir)
        self.loop = asyncio.new_event_loop()
        self._bg_tasks: list[asyncio.Task] = []
        self.thread = threading.Thread(target=self._run_loop, name="cfvantage-engine", daemon=True)

    def _run_loop(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    async def _async_start(self):
        port = await self.bridge.start()
        self._bg_tasks.append(self.loop.create_task(self.orch.refresh_speed_sources()))
        return port

    def start(self) -> str:
        self.thread.start()
        port = asyncio.run_coroutine_threadsafe(self._async_start(), self.loop).result(timeout=15)
        url = f"http://127.0.0.1:{port}/?token={self.bridge.token}"
        self.logger.info("Bridge ready: %s | export dir: %s", url, self.export_dir)
        return url

    def shutdown(self):
        try:
            self.orch.cancel()
            for t in self._bg_tasks:
                if not t.done():
                    self.loop.call_soon_threadsafe(t.cancel)
            asyncio.run_coroutine_threadsafe(self.bridge.stop(), self.loop).result(timeout=3)
        except Exception:
            pass
        try:
            self.loop.call_soon_threadsafe(self.loop.stop)
        except Exception:
            pass
        self.storage.close()


def run_browser_mode(rt: Runtime, url: str) -> int:
    """Fallback: open the local UI in the default browser and keep the engine alive."""
    webbrowser.open(url)
    rt.logger.info("Opened interface in default browser")
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(
            0, "CFVantage 优选工作台已在浏览器中打开，本地服务正在运行。\n\n点击「确定」将停止任务并退出程序。",
            "CFVantage 优选工作台", 0x40,
        )
    except Exception:
        input("按回车键退出...")
    rt.shutdown()
    return 0


def run_gui(rt: Runtime, force_browser: bool = False) -> int:
    url = rt.start()
    if force_browser:
        return run_browser_mode(rt, url)
    cfg = rt.config.data
    w = webview.create_window(
        "CFVantage 优选工作台",
        url=url,
        width=cfg["ui"]["window_width"],
        height=cfg["ui"]["window_height"],
        min_size=(860, 620),
        text_select=True,
        js_api=NativeDialogs(rt),
    )

    def on_closing():
        try:
            if rt.orch.current_task and not rt.orch.current_task.done():
                answer = w.evaluate_js("confirm('当前有任务正在运行，确定停止并退出吗？')")
                if not answer:
                    return False
                rt.orch.cancel()
        except Exception:
            pass
        rt.shutdown()
        return True

    try:
        w.events.closing += on_closing
    except Exception:
        pass
    try:
        webview.start(
            gui="edgechromium", debug=False,
            storage_path=str(rt.app / "webview2"),
        )
    except Exception as exc:
        rt.logger.warning("WebView2 unavailable (%s), falling back to browser mode", exc)
        return run_browser_mode(rt, url)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="CFVantage 优选工作台")
    parser.add_argument("--browser", action="store_true", help="使用默认浏览器打开界面（WebView2 异常时的兜底方式）")
    args = parser.parse_args()
    rt = Runtime()
    sys.excepthook = lambda t, v, tb: rt.logger.error("Unhandled exception: %s\n%s", v, "".join(traceback.format_tb(tb)))
    rt.logger.info("CFVantage starting")
    try:
        return run_gui(rt, force_browser=args.browser)
    except Exception as exc:
        rt.logger.error("Fatal: %s", exc)
        print(f"启动失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
