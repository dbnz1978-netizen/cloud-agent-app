from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class UpdateAsset:
    kind: str
    asset_id: int
    filename: str
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class UpdateManifest:
    version: str
    channel: str
    published_at: str
    minimum_updater_version: str
    minimum_version: str
    release_notes: str
    release_url: str
    packages: dict[str, UpdateAsset]
    raw: dict[str, Any]


@dataclass(frozen=True)
class UpdateCheckResult:
    current_version: str
    latest_version: str
    update_available: bool
    update_required: bool
    manifest: UpdateManifest
