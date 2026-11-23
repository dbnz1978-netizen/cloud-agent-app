from __future__ import annotations

import json
import os
import tempfile
from math import exp, log
from copy import deepcopy
from pathlib import Path
from threading import RLock

from .paths import CONFIG_PATH, SANDBOX_ROOT

DEFAULT_CONFIG = {
    "appearance": {
        "theme": "light",
    },
    "cloud_agent": {
        "enabled": True,
        "repository": "",
        "branch": "main",
        "token_enc": "",
        "poll_seconds": 5,
        "poll_min_seconds": 5,
        "poll_max_seconds": 3600,
        "max_concurrent_jobs": 2,
        "streams": [],
        "agents": [],
    },
    "updates": {
        "access_token_enc": "",
    },
    "speech": {
        "enabled": True,
        "receive": True,
        "send": True,
        "receive_error": True,
        "send_error": True,
        "processing_error": True,
        "connection_error": True,
        "connection_restored": True,
        "volume": 85,
        "rate": 0,
    },
    "sandbox": {
        "path": str(SANDBOX_ROOT),
        "path_mode": "project",
        "timeout_seconds": 1800,
        "execution_mode": "full_access",
        "risk_acknowledged": True,
        "client_id": "",
    },
}


MIN_POLL_SECONDS = 5
MAX_POLL_SECONDS = 3600
DEFAULT_POLL_SECONDS = 5
POLL_SLIDER_STEPS = 500


def normalize_poll_seconds(value: object, default: int = DEFAULT_POLL_SECONDS) -> int:
    try:
        seconds = int(value)
    except (TypeError, ValueError, OverflowError):
        seconds = default
    return max(MIN_POLL_SECONDS, min(MAX_POLL_SECONDS, seconds))


def poll_seconds_to_slider_position(value: object, steps: int = POLL_SLIDER_STEPS) -> int:
    """Map 5..3600 seconds to a logarithmic 0..steps slider position."""
    seconds = normalize_poll_seconds(value)
    steps = max(1, int(steps))
    ratio = log(seconds / MIN_POLL_SECONDS) / log(MAX_POLL_SECONDS / MIN_POLL_SECONDS)
    return max(0, min(steps, round(ratio * steps)))


def poll_slider_position_to_seconds(position: object, steps: int = POLL_SLIDER_STEPS) -> int:
    """Map a logarithmic slider position back to a whole-second interval."""
    try:
        raw = int(position)
    except (TypeError, ValueError, OverflowError):
        raw = 0
    steps = max(1, int(steps))
    raw = max(0, min(steps, raw))
    return normalize_poll_seconds(
        round(MIN_POLL_SECONDS * exp(log(MAX_POLL_SECONDS / MIN_POLL_SECONDS) * raw / steps))
    )


def format_poll_seconds(value: object) -> str:
    seconds = normalize_poll_seconds(value)
    if seconds < 60:
        return f"{seconds} сек."
    if seconds == 3600:
        return "1 час"
    minutes, remainder = divmod(seconds, 60)
    if remainder:
        return f"{minutes} мин. {remainder} сек."
    if minutes % 10 == 1 and minutes % 100 != 11:
        return f"{minutes} минута"
    if 2 <= minutes % 10 <= 4 and not 12 <= minutes % 100 <= 14:
        return f"{minutes} минуты"
    return f"{minutes} минут"


def _merge(defaults: dict, incoming: object) -> dict:
    result = deepcopy(defaults)
    if not isinstance(incoming, dict):
        return result
    for key, value in incoming.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key].update(value)
        else:
            result[key] = value
    return result


class ConfigStore:
    """Small atomic configuration store used only by Cloud Agent and its sandbox."""

    def __init__(self, path: Path = CONFIG_PATH):
        self.path = Path(path)
        self._lock = RLock()
        self.data = self.load()
        self.save({})

    def load(self) -> dict:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            raw = {}
        data = _merge(DEFAULT_CONFIG, raw)
        # The acknowledgement UI has been removed; it is an internal gate only.
        # Keep it enabled for existing installations as well as fresh profiles.
        data.setdefault("sandbox", {})["risk_acknowledged"] = True
        # Queue polling and concurrency are application-managed, not user settings.
        cloud = data.setdefault("cloud_agent", {})
        cloud["poll_seconds"] = 5
        cloud.pop("poll_min_seconds", None)
        cloud.pop("poll_max_seconds", None)
        cloud.pop("max_concurrent_jobs", None)
        return data

    def save(self, patch: dict | None = None) -> dict:
        with self._lock:
            if patch:
                for key, value in patch.items():
                    if key in self.data and isinstance(self.data[key], dict) and isinstance(value, dict):
                        self.data[key].update(value)
                    else:
                        self.data[key] = value
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, temp_name = tempfile.mkstemp(prefix="cloud-agent-", suffix=".tmp", dir=self.path.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump(self.data, stream, ensure_ascii=False, indent=2)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temp_name, self.path)
            finally:
                try:
                    os.unlink(temp_name)
                except FileNotFoundError:
                    pass
            return deepcopy(self.data)

    def snapshot(self) -> dict:
        with self._lock:
            return deepcopy(self.data)
