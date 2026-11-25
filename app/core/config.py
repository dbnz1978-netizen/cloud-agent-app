from __future__ import annotations

import json
import os
import re
import uuid
import tempfile
from math import exp, log
from copy import deepcopy
from pathlib import Path
from threading import RLock
import urllib.parse

from .paths import CONFIG_PATH, SANDBOX_ROOT
from app.core.agents import normalize_agent_tombstones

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
        "streams": [],
        "agents": [],
        "installation_id": "",
        "agent_tombstones": [],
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
        cloud = data.setdefault("cloud_agent", {})
        installation_id = str(cloud.get("installation_id") or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{32}", installation_id):
            installation_id = uuid.uuid4().hex
        cloud["installation_id"] = installation_id
        try:
            cloud["agent_tombstones"] = normalize_agent_tombstones(cloud.get("agent_tombstones"))
        except (TypeError, ValueError):
            # A malformed optional marker list must not prevent the application from starting.
            cloud["agent_tombstones"] = []
        old_repository = str(cloud.get("repository") or "").strip()
        old_branch = str(cloud.get("branch") or "main").strip() or "main"
        old_token = str(cloud.get("token_enc") or "").strip()
        old_site_url = str(cloud.get("main_site_url") or "").strip()

        # Move the former privileged primary connection into an ordinary stream.
        # Keep its old ID as an alias so already queued jobs can still be routed.
        streams = cloud.get("streams")
        if not isinstance(streams, list):
            streams = []
        migrated: list[dict] = []
        legacy_key_ref = ""
        legacy_domain = ""
        try:
            hosting_path = SANDBOX_ROOT / "sbx_config.json"
            hosting = json.loads(hosting_path.read_text(encoding="utf-8"))
            legacy_key_ref = str(hosting.get("site_key_ref") or "").strip()
            legacy_domain = str(hosting.get("domain") or "").strip().lower()
        except (OSError, ValueError, TypeError, AttributeError):
            pass

        legacy_record_found = False
        has_default_id = any(
            isinstance(item, dict) and str(item.get("id") or "").strip().lower() == "default"
            for item in streams
        )
        for raw_item in streams:
            if not isinstance(raw_item, dict):
                continue
            item = dict(raw_item)
            if str(item.get("id") or "").strip().lower() == "main":
                aliases = item.get("legacy_ids")
                if not isinstance(aliases, (list, tuple, set)):
                    aliases = []
                item["id"] = "legacy_main" if has_default_id else "default"
                item["legacy_ids"] = sorted({str(value) for value in aliases if str(value).strip()} | {"main"})
                item["name"] = str(item.get("name") or "Рабочий поток").replace("Основной поток", "Рабочий поток")
                legacy_record_found = True
            else:
                aliases = item.get("legacy_ids")
                if not isinstance(aliases, (list, tuple, set)):
                    item["legacy_ids"] = []
            if old_repository and not str(item.get("repository") or "").strip():
                item["repository"] = old_repository
            if old_branch and not str(item.get("branch") or "").strip() and str(item.get("repository") or "") == old_repository:
                item["branch"] = old_branch
            if old_token and not str(item.get("token_enc") or "").strip():
                item["token_enc"] = old_token
            item_site = str(item.get("site_url") or "").strip()
            if str(raw_item.get("id") or "").strip().lower() == "main" and not item_site:
                migrated_site_url = old_site_url or (f"https://{legacy_domain}" if legacy_domain else "")
                if migrated_site_url:
                    item["site_url"] = migrated_site_url
                    item_site = migrated_site_url
            try:
                item_host = urllib.parse.urlsplit(item_site if "://" in item_site else ("https://" + item_site) if item_site else "").hostname or ""
            except ValueError:
                item_host = ""
            if legacy_key_ref and legacy_domain and item_host.lower() == legacy_domain and not str(item.get("site_key_enc") or "").strip():
                item["site_key_enc"] = legacy_key_ref
            migrated.append(item)

        has_legacy_connection = bool(
            old_token or old_site_url or legacy_record_found
            or (old_repository and old_repository.casefold() != "dbnz1978-netizen/chatgpt-cloud-agent")
        )
        if has_legacy_connection and not legacy_record_found:
            # Preserve the former root-level connection as its own record even
            # when the user already had an ordinary stream named "default".
            legacy_stream_id = "legacy_main" if has_default_id else "default"
            site_url = old_site_url or (f"https://{legacy_domain}" if legacy_domain else "")
            migrated.insert(0, {
                "id": legacy_stream_id,
                "legacy_ids": ["main"],
                "name": "Рабочий поток",
                "site_url": site_url,
                "repository": old_repository,
                "branch": old_branch,
                "token_enc": old_token,
                "site_key_enc": legacy_key_ref,
                "enabled": True,
            })

        # Persist stream normalization even when no root-level migration was needed.
        cloud["streams"] = migrated
        if has_legacy_connection:
            cloud["repository"] = ""
            cloud["branch"] = "main"
            cloud["token_enc"] = ""
            cloud["main_site_url"] = ""

        # Queue polling is intentionally fixed; the old opt-in acknowledgement
        # was a UI gate, not a sandbox security boundary.
        cloud.pop("poll_min_seconds", None)
        cloud.pop("poll_max_seconds", None)
        cloud.pop("max_concurrent_jobs", None)
        cloud["poll_seconds"] = 5
        data.setdefault("sandbox", {})["risk_acknowledged"] = True
        return data

    def save(self, patch: dict | None = None) -> dict:
        with self._lock:
            if patch:
                for key, value in patch.items():
                    if key in self.data and isinstance(self.data[key], dict) and isinstance(value, dict):
                        self.data[key].update(value)
                    else:
                        self.data[key] = value
            cloud = self.data.setdefault("cloud_agent", {})
            installation_id = str(cloud.get("installation_id") or "").strip().lower()
            if not re.fullmatch(r"[0-9a-f]{32}", installation_id):
                installation_id = uuid.uuid4().hex
            cloud["installation_id"] = installation_id
            cloud["agent_tombstones"] = normalize_agent_tombstones(cloud.get("agent_tombstones"))
            cloud.pop("poll_min_seconds", None)
            cloud.pop("poll_max_seconds", None)
            cloud.pop("max_concurrent_jobs", None)
            cloud["poll_seconds"] = 5
            self.data.setdefault("sandbox", {})["risk_acknowledged"] = True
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
