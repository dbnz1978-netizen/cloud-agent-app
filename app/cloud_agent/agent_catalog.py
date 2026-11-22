from __future__ import annotations

import hashlib
import json
from pathlib import Path

from app.core.agents import normalize_agent_records
from app.core.agent_workspace import agent_script_path
from app.core.paths import AGENTS_ROOT


AGENT_CATALOG_PATH = "agents/catalog.json"
AGENT_CATALOG_SCHEMA = "cloud-agent-agent-catalog/v1"


def build_agent_catalog(cloud_config: dict, *, agents_root: Path | None = None) -> dict:
    """Return a public, credential-free catalog for the connected queue repository."""
    root = Path(agents_root or AGENTS_ROOT)
    public_agents = []
    for profile in normalize_agent_records(cloud_config or {}):
        required_secrets = [
            {
                "name": item["name"],
                "placeholder": item["placeholder"],
                "label": item.get("label", ""),
            }
            for item in profile.get("secrets", [])
        ]
        try:
            script_available = agent_script_path(profile["id"], root=root).is_file()
        except (OSError, ValueError):
            script_available = False
        public_agents.append({
            "id": profile["id"],
            "name": profile["name"],
            "role": profile["role"],
            "description": profile["description"],
            "instructions": profile["instructions"],
            "enabled": profile["enabled"],
            "required_secrets": required_secrets,
            "local_module_available": script_available,
        })
    return {
        "schema": AGENT_CATALOG_SCHEMA,
        "catalog_version": 1,
        "agents": public_agents,
    }


def serialize_agent_catalog(catalog: dict) -> tuple[str, str]:
    """Serialize deterministically and return JSON plus its SHA-256 revision."""
    payload = json.dumps(catalog, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    revision = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return payload, revision
