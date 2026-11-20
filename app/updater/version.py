from __future__ import annotations

from pathlib import Path

from app.core.paths import APP_ROOT


def get_current_version() -> str:
    """Read the version from the portable/source root, falling back safely."""
    version_file = APP_ROOT / "VERSION"
    try:
        value = version_file.read_text(encoding="utf-8").strip()
    except OSError:
        value = ""
    if value and len(value) <= 32 and all(part.isdigit() for part in value.split(".")) and len(value.split(".")) == 3:
        return value
    return "1.4.2"
