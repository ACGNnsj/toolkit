# -*- mode: python ; coding: utf-8 -*-
r"""Production onedir spec for Weibo Batch Report (issue #28).

Build from repo root with the project venv (see README "打包构建"):
  uv pip install --python .venv\Scripts\python.exe -r packaging\requirements-build.txt
  .venv\Scripts\python.exe -m playwright install chromium
  .venv\Scripts\python.exe -m PyInstaller --noconfirm --clean packaging\weibo-report.spec
Then copy the complete Chromium next to the exe (version must match
playwright 1.65.2, i.e. chromium-1255):
  Copy-Item -Recurse "$env:LOCALAPPDATA\ms-playwright\chromium-1255" dist\weibo-report\browsers\chromium-1255
"""
import os
from PyInstaller.utils.hooks import collect_all

REPO = os.path.normpath(os.path.join(SPECPATH, ".."))
ENTRY = os.path.join(SPECPATH, "entry.py")
STATIC_SRC = os.path.join(REPO, "src", "weibo_report", "static")
SRC = os.path.join(REPO, "src")

datas_pw, binaries_pw, hidden_pw = collect_all("playwright")

# STATIC resolution in src/weibo_report/app.py is Path(__file__).with_name("static").
# PyInstaller puts the package under _MEIPASS, so ship static/ as _MEIPASS/weibo_report/static.
datas = [(STATIC_SRC, "weibo_report/static")] + list(datas_pw)
binaries = list(binaries_pw)
hiddenimports = list(hidden_pw) + [
    "weibo_report.__main__", "weibo_report.__init__",
    "uvicorn.logging", "uvicorn.loops", "uvicorn.loops.auto",
    "uvicorn.protocols", "uvicorn.protocols.http", "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets", "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan", "uvicorn.lifespan.on",
    "weibo_report.weibo_adapter", "weibo_report.collector",
]

a = Analysis(
    [ENTRY],
    pathex=[SRC],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "matplotlib", "numpy", "pandas"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="weibo-report",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="weibo-report",
)
