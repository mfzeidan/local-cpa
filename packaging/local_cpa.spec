# -*- mode: python ; coding: utf-8 -*-
"""
Reproducible, zero-bloat PyInstaller spec for LocalCPA Desktop (macOS .app & Windows .exe).

Build:
  pyinstaller --clean --noconfirm packaging/local_cpa.spec

Design invariants:
  - Core LocalCPA has ZERO third-party dependencies (pure Python stdlib).
  - Bundles only static UI assets, system prompts, and the Open US Merchant Pack.
  - Excludes unused GUI/test/doc stdlib modules to minimize binary size and attack surface.
  - Launches strictly on 127.0.0.1 via packaging/desktop_launcher.py (IRC § 7216 safe).
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent  # noqa: F821
SRC = ROOT / "src"
PKG = SRC / "local_cpa"

datas = [
    (str(PKG / "static"), "local_cpa/static"),
    (str(PKG / "prompts"), "local_cpa/prompts"),
    (str(PKG / "merchant_pack.json"), "local_cpa"),
]

excludes = [
    "tkinter",
    "unittest",
    "test",
    "pydoc",
    "doctest",
    "lib2to3",
    "distutils",
    "setuptools",
    "pip",
    "pytest",
    "numpy",
    "pandas",
    "scipy",
    "matplotlib",
    "fitz",
    "pymupdf",
]
# Only exclude Pillow when optional MIT pdfplumber is not installed in the build env
if importlib.util.find_spec("pdfplumber") is None:
    excludes.append("PIL")

hiddenimports = [
    "local_cpa",
    "local_cpa.web",
    "local_cpa.cli",
    "local_cpa.mcp_server",
    "local_cpa.agent_mcp",
    "local_cpa.xlsx_export",
    "local_cpa.pdf_intake",
    "local_cpa.receipt_ocr",
    "local_cpa.receipts",
    "local_cpa.csv_formats",
    "local_cpa.setup_wizard",
]

a = Analysis(  # noqa: F821
    [str(ROOT / "packaging" / "desktop_launcher.py")],
    pathex=[str(SRC)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)

pyz = PYZ(a.pure)  # noqa: F821

exe = EXE(  # noqa: F821
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="LocalCPA",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=(sys.platform != "darwin"),
    disable_windowed_traceback=False,
)

coll = COLLECT(  # noqa: F821
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="LocalCPA",
)

if sys.platform == "darwin":
    app = BUNDLE(  # noqa: F821
        coll,
        name="LocalCPA.app",
        icon=None,
        bundle_identifier="org.localcpa.workbench",
        info_plist={
            "CFBundleDisplayName": "LocalCPA",
            "CFBundleShortVersionString": "0.5.0",
            "CFBundleVersion": "0.5.0",
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "12.0",
        },
    )
