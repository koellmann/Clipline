# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the Creator Library package (``creator_desktop.py``).

Run through ``scripts/packaging/build_package.py``; it adds the native editor,
FFmpeg, the private worker Python and the file list around this frozen folder.

One-folder, windowed, no UPX: nothing unpacks or rewrites itself at start, so
every EXE and DLL keeps the bytes that were hashed and signed.

Set ``CLIPLINE_ACCEPTANCE_DRIVER=1`` to also build ``clipline-acceptance.exe``
from ``scripts/packaging/acceptance_driver.py``. It shares this frozen folder so
release acceptance exercises the frozen services; the build script keeps it out
of the shipped package.
"""
import os
from pathlib import Path

ROOT = Path(SPECPATH)

datas = [
    ("static/favicon.ico", "static"),
    ("static/img/app-icon.svg", "static/img"),
    ("native/services/caption_runtime_lock.json", "native/services"),
    # Launch gates run as scripts under the private worker Python.
    ("native/services/caption_audio_gate.py", "native/services"),
    ("native/services/filmcraft_launch_gate.py", "native/services"),
    ("native/services/caption_worker/launch_gate.py", "native/services/caption_worker"),
] + [(str(path.relative_to(ROOT)), "native/core") for path in sorted((ROOT / "native" / "core").glob("*.sql"))]

excludes = [
    # The Creator Library has no web view and no in-process caption stack. A stray
    # import must fail the build size check rather than add hundreds of megabytes.
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebChannel",
    "torch",
    "numpy",
    "scipy",
    "faster_whisper",
    "pyannote",
    "ctranslate2",
    "flask",
    "werkzeug",
    "jinja2",
    "tkinter",
]


def analysis(script, hiddenimports=()):
    return Analysis(
        [script],
        pathex=[str(ROOT)],
        binaries=[],
        datas=datas,
        hiddenimports=list(hiddenimports),
        hookspath=[],
        hooksconfig={},
        runtime_hooks=[],
        excludes=excludes,
        noarchive=False,
        optimize=0,
    )


def executable(a, name, console):
    return EXE(
        PYZ(a.pure),
        a.scripts,
        [],
        exclude_binaries=True,
        name=name,
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=console,
        disable_windowed_traceback=False,
        icon=["static/favicon.ico"],
    )


app = analysis("creator_desktop.py")
# The analysis modules are looked up by name when a command needs them.
agent = analysis("clipline_agent.py", ["native.agent.moments", "native.agent.quality"])
parts = [executable(app, "Clipline", console=False), app.binaries, app.datas,
         executable(agent, "clipline-agent", console=True), agent.binaries, agent.datas]
if os.environ.get("CLIPLINE_ACCEPTANCE_DRIVER") == "1":
    driver = analysis("scripts/packaging/acceptance_driver.py")
    parts += [executable(driver, "clipline-acceptance", console=True), driver.binaries, driver.datas]

COLLECT(*parts, strip=False, upx=False, name="Clipline")
