"""Build single-file Windows EXE with PyInstaller."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
sep = os.pathsep  # ';' on Windows

cmd = [
    sys.executable, "-m", "PyInstaller",
    "--noconfirm", "--clean", "--onefile", "--noconsole",
    "--name", "CFVantage",
    "--icon", str(ROOT / "assets" / "icon.ico"),
    "--distpath", str(ROOT / "dist"),
    "--workpath", str(ROOT / "build"),
    "--specpath", str(ROOT / "build"),
    "--add-data", f"{ROOT / 'ui'}{sep}ui",
    "--add-data", f"{ROOT / 'data'}{sep}data",
]
import webview as _wv
_lib = Path(_wv.__file__).parent / "lib"
for _dll in ("Microsoft.Web.WebView2.Core.dll", "Microsoft.Web.WebView2.WinForms.dll",
             "WebBrowserInterop.x64.dll", "WebBrowserInterop.x86.dll"):
    cmd += ["--add-binary", f"{_lib / _dll}{sep}."]
for _arch in ("win-x64", "win-x86", "win-arm64"):
    _loader = _lib / "runtimes" / _arch / "native" / "WebView2Loader.dll"
    if _loader.exists():
        cmd += ["--add-binary", f"{_loader}{sep}{_arch}"]
cmd += [
    "--hidden-import", "webview.platforms.edgechromium",
    "--hidden-import", "clr_loader",
    "--hidden-import", "aiohttp",
    "--exclude-module", "tkinter",
    "--exclude-module", "unittest",
    "--exclude-module", "pydoc_data",
    str(ROOT / "main.py"),
]
print("BUILD CMD:", " ".join(cmd))
raise SystemExit(subprocess.call(cmd, cwd=str(ROOT)))
