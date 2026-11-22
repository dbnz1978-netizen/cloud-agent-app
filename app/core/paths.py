from __future__ import annotations

import sys
from pathlib import Path


def application_root() -> Path:
    """Return the writable folder containing the portable app.

    Frozen builds keep persistent state beside CloudAgent.exe. Source runs use
    the project root. Paths are recalculated from the executable location, so
    the entire folder can move to another drive or Windows computer.
    """
    if getattr(sys, "frozen", False):
        root = Path(sys.executable).resolve().parent
    else:
        root = Path(__file__).resolve().parents[2]
    root.mkdir(parents=True, exist_ok=True)
    return root


APP_ROOT = application_root()
PORTABLE_MARKER = APP_ROOT / "portable.mode"
try:
    if not PORTABLE_MARKER.exists():
        PORTABLE_MARKER.write_text("Cloud Agent portable folder v1\n", encoding="ascii")
except OSError:
    # The application will report individual write failures at the operation
    # that needs storage; do not create data outside APP_ROOT as a fallback.
    pass

SANDBOX_ROOT = APP_ROOT / "sandbox"
CONFIG_PATH = APP_ROOT / "config.json"
LOG_PATH = APP_ROOT / "cloud_agent.log"
STATS_PATH = APP_ROOT / "cloud_agent_stats.json"
CONTROL_PATH = APP_ROOT / "cloud_agent_control.json"
JOBS_ROOT = APP_ROOT / "jobs"
AGENTS_ROOT = APP_ROOT / "agents"
DATA_ROOT = APP_ROOT / "data"
VAULT_ROOT = DATA_ROOT / "vault"
VAULT_PATH = VAULT_ROOT / "secrets.vault"
AGENT_CONFIG_ROOT = DATA_ROOT / "config"
FILES_ROOT = APP_ROOT / "files"
BACKUPS_ROOT = APP_ROOT / "backups"
CACHE_ROOT = APP_ROOT / "cache"

for _directory in (
    SANDBOX_ROOT, JOBS_ROOT, AGENTS_ROOT, DATA_ROOT, VAULT_ROOT, AGENT_CONFIG_ROOT,
    FILES_ROOT, BACKUPS_ROOT, CACHE_ROOT,
):
    _directory.mkdir(parents=True, exist_ok=True)
