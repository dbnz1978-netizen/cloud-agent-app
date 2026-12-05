# -*- mode: python ; coding: utf-8 -*-

# Bundle the small helpers. Python, Selenium, Chrome, Node.js and Git are installed
# on first launch into the sibling sandbox folder next to CloudAgent.exe for portability.
sandbox_files = (
    "handler.py", "sbx.py", "sbx_ipc.py", "shared_client.py", "task_dispatcher.py",
    "appcontainer_runner.py", "appcontainer_broker.py", "network_gateway.py",
    "sandbox.ico",
)
datas = [(f"sandbox/{name}", "sandbox") for name in sandbox_files]
# Bundled first-party agent modules are immutable application resources; the runtime
# copies them into a user's agent workspace using a hash-checked, backup-aware migration.
datas += [("app/bundled_agents/crazyrouter-image/agent.py", "app/bundled_agents/crazyrouter-image")]
# Loaded from disk relative to app.sandbox.controller.__file__ by the shared-service launcher.
datas += [("app/sandbox/shared_service.py", "app/sandbox")]
# Ship the exact PHP package which the runtime synchronizer installs on hosting.
dch_component_files = (
    "manifest.json",
    "VERSION",
    "README_RU.md",
    "handler/handler.php",
    "handler/handler_security.php",
    "handler/allowed_site_paths.example.json",
    "handler/README_handler_storage.txt",
    "updater/updater.php",
    # Temporary migration-only resources for existing v1.0/v1.1 installations.
    # They are not deployed as an additional set on the hosting account.
    "compat/handler.php",
    "compat/handler_security.php",
    "compat/dch-updater.php",
    "legacy/handler.php",
    "legacy/handler_security.php",
    "legacy/dch-updater.php",
    "docs/API_V2_RU.md",
    "docs/INSTALL_HOSTING_RU.md",
    "docs/API_V2_CONTRACT_RU.md",
    "docs/DB_SAFE_OPERATIONS_RU.md",
    "database/install_idempotency.sql",
)
dch_component_root = "server_components/dch_site_handler"
datas += [
    (
        f"{dch_component_root}/{name}",
        f"{dch_component_root}/{name.rpartition('/')[0]}".rstrip("/"),
    )
    for name in dch_component_files
]
icon_names = (
    "overview.svg", "agents.svg", "streams.svg", "sync.svg", "instructions.svg",
    "instructions-white.svg", "voice.svg", "logs.svg", "moon.svg", "sun.svg",
    "update.svg", "settings-white.svg", "status-active.svg", "status-ready.svg",
    "status-waiting.svg", "trash.svg", "stop.svg", "info.svg", "retry.svg",
    "external-link.svg", "folder.svg", "file.svg", "export.svg", "import.svg",
)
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
