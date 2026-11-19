from __future__ import annotations

import sys
from pathlib import Path


def application_root() -> Path:
    """Return the writable folder containing the portable app.

    Frozen builds store all persistent state next to CloudAgent.exe. Source runs
    use the project root. No settings, runtime, jobs or logs are placed in
    AppData/LocalAppData, so the complete folder can be moved to another drive.
    """
    if getattr(sys, "frozen", False):
        root = Path(sys.executable).resolve().parent
    else:
        # app/core/paths.py -> app/core -> app -> project root
        root = Path(__file__).resolve().parents[2]
    root.mkdir(parents=True, exist_ok=True)
    return root


APP_ROOT = application_root()
SANDBOX_ROOT = APP_ROOT / "sandbox"
CONFIG_PATH = APP_ROOT / "config.json"
LOG_PATH = APP_ROOT / "cloud_agent.log"
STATS_PATH = APP_ROOT / "cloud_agent_stats.json"
CONTROL_PATH = APP_ROOT / "cloud_agent_control.json"
JOBS_ROOT = APP_ROOT / "jobs"

for _directory in (SANDBOX_ROOT, JOBS_ROOT):
    _directory.mkdir(parents=True, exist_ok=True)
