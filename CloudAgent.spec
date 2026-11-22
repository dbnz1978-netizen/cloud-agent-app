# -*- mode: python ; coding: utf-8 -*-

# Bundle the small helpers. Python, Selenium and Chrome are installed on first
# launch into the sibling sandbox folder next to CloudAgent.exe for portability.
sandbox_files = (
    "handler.py", "sbx.py", "sbx_ipc.py", "shared_client.py", "task_dispatcher.py",
    "appcontainer_runner.py", "appcontainer_broker.py", "network_gateway.py",
    "sandbox.ico",
)
datas = [(f"sandbox/{name}", "sandbox") for name in sandbox_files]
# Loaded from disk relative to app.sandbox.controller.__file__ by the shared-service launcher.
datas += [("app/sandbox/shared_service.py", "app/sandbox")]
icon_names = ("overview.svg", "github.svg", "streams.svg", "sync.svg", "instructions.svg", "instructions-white.svg", "voice.svg", "logs.svg", "moon.svg", "sun.svg", "update.svg", "vault.svg")
datas += [(f"app/ui/icons/{name}", "app/ui/icons") for name in icon_names]
datas += [("VERSION", ".")]
hiddenimports = ["PySide6.QtCore", "PySide6.QtGui", "PySide6.QtWidgets", "PySide6.QtSvg", "requests", "cryptography.hazmat.bindings._rust"]

a = Analysis(
    ["app/main.py"],
    pathex=["."],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "unittest", "pydoc", "doctest", "pytest"],
    noarchive=False,
    optimize=1,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="CloudAgent",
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
    icon="sandbox/sandbox.ico",
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="CloudAgent_Portable",
)
