# -*- mode: python ; coding: utf-8 -*-

# Standalone helper: it waits for the GUI process, verifies the package hash,
# stages files, preserves user data, backs up replacements and restarts the app.
a = Analysis(
    ["app/updater/cli.py"],
    pathex=["."],
    binaries=[],
    datas=[],
    hiddenimports=[
        "app.updater.installer",
        "cryptography.hazmat.bindings._rust",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "unittest", "pydoc", "doctest", "pytest", "PySide6"],
    noarchive=False,
    optimize=1,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="CloudAgentUpdater",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
