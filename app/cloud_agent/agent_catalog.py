from __future__ import annotations

import ast
import hashlib
import json
import re
from datetime import datetime, timezone, timedelta
from pathlib import Path

from app.core.agents import (
    AGENT_ID_RE, AGENT_SECRET_NAME_RE, normalize_agent_records,
    normalize_agent_tombstones,
)
from app.core.agent_workspace import agent_script_path
from app.core.paths import AGENTS_ROOT


AGENT_CATALOG_PATH = "agents/catalog.json"
AGENT_CATALOG_SCHEMA = "cloud-agent-agent-catalog/v1"
AGENT_CATALOG_MANAGED_BY = "Cloud Agent"
AGENT_INSTANCE_CATALOG_DIR = "agents/instances"
AGENT_INSTANCE_CATALOG_SCHEMA = "cloud-agent-agent-instance/v1"
INSTALLATION_ID_RE = re.compile(r"^[0-9a-f]{32}$")

_LEGACY_ROOT_FIELDS = {"schema", "catalog_version", "agents"}
_CURRENT_ROOT_FIELDS = _LEGACY_ROOT_FIELDS | {"managed_by"}
_LEGACY_AGENT_FIELDS = {
    "id", "name", "role", "description", "instructions", "enabled",
    "required_secrets", "local_module_available", "module_ready",
}
_CURRENT_AGENT_FIELDS = _LEGACY_AGENT_FIELDS | {"secret_references_present", "module_status"}
_MODULE_STATUSES = {
    "ready_static",
    "missing",
    "unreadable",
    "invalid_encoding",
    "invalid_syntax",
    "invalid_path",
    "entrypoint_missing",
    "async_entrypoint_unsupported",
    "invalid_entrypoint_signature",
    "not_implemented",
}


def _inspect_agent_module(script: Path) -> tuple[bool, bool, str]:
    """Perform a static entry-point check; this does not execute the module."""
    if script.is_symlink() or not script.is_file():
        return False, False, "missing"
    try:
        source = script.read_text(encoding="utf-8")
        module_tree = ast.parse(source, filename=str(script))
    except UnicodeDecodeError:
        return True, False, "invalid_encoding"
    except SyntaxError:
        return True, False, "invalid_syntax"
    except OSError:
        return False, False, "unreadable"
    except ValueError:
        return False, False, "invalid_path"

    run_function = next(
        (
            node for node in module_tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "run"
        ),
        None,
    )
    if run_function is None:
        return True, False, "entrypoint_missing"
    if isinstance(run_function, ast.AsyncFunctionDef):
        return True, False, "async_entrypoint_unsupported"

    positional = [*run_function.args.posonlyargs, *run_function.args.args]
    required_positional = len(positional) - len(run_function.args.defaults)
    accepts_context = bool(positional or run_function.args.vararg) and required_positional <= 1
    required_keyword_only = any(
        default is None for default in run_function.args.kw_defaults
    )
    if not accepts_context or required_keyword_only:
        return True, False, "invalid_entrypoint_signature"

    not_implemented = any(
        isinstance(node, ast.Raise)
        and isinstance(node.exc, ast.Call)
        and isinstance(node.exc.func, ast.Name)
        and node.exc.func.id == "NotImplementedError"
        for node in ast.walk(run_function)
    )
    if not_implemented:
        return True, False, "not_implemented"
    return True, True, "ready_static"


def build_agent_catalog(cloud_config: dict, *, agents_root: Path | None = None) -> dict:
    """Return public, credential-free agent metadata for a connected queue repository."""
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
            script = agent_script_path(profile["id"], root=root)
            script_available, module_ready, module_status = _inspect_agent_module(script)
        except (OSError, ValueError):
            script_available, module_ready, module_status = False, False, "invalid_path"

        public_agents.append({
            "id": profile["id"],
            "name": profile["name"],
            "role": profile["role"],
            "description": profile["description"],
            "instructions": profile["instructions"],
            "enabled": profile["enabled"],
            "required_secrets": required_secrets,
            "secret_references_present": all(bool(item.get("reference")) for item in profile.get("secrets", [])),
            "local_module_available": script_available,
            "module_ready": module_ready,
            "module_status": module_status,
        })
    return {
        "schema": AGENT_CATALOG_SCHEMA,
        "catalog_version": 1,
        "managed_by": AGENT_CATALOG_MANAGED_BY,
        "agents": public_agents,
    }


def is_managed_agent_catalog(content: str) -> bool:
    """Recognize current and legacy Cloud Agent catalogs before updating the reserved path.

    Legacy files predate the managed_by marker, so their exact schema and field
    shape are accepted for a one-time safe migration. Unknown fields and unrelated
    JSON documents are treated as user-owned and are never overwritten.
    """
    try:
        document = json.loads(content)
    except (TypeError, ValueError):
        return False
    if not isinstance(document, dict):
        return False
    root_fields = set(document)
    if root_fields not in (_LEGACY_ROOT_FIELDS, _CURRENT_ROOT_FIELDS):
        return False
    if (
        document.get("schema") != AGENT_CATALOG_SCHEMA
        or type(document.get("catalog_version")) is not int
        or document.get("catalog_version") != 1
    ):
        return False
    if "managed_by" in document and document.get("managed_by") != AGENT_CATALOG_MANAGED_BY:
        return False

    agents = document.get("agents")
    if not isinstance(agents, list) or len(agents) > 100:
        return False
    seen_ids: set[str] = set()
    for agent in agents:
        if not isinstance(agent, dict):
            return False
        fields = set(agent)
        if fields not in (_LEGACY_AGENT_FIELDS, _CURRENT_AGENT_FIELDS):
            return False
        agent_id = agent.get("id")
        if not isinstance(agent_id, str) or not AGENT_ID_RE.fullmatch(agent_id) or agent_id in seen_ids:
            return False
        seen_ids.add(agent_id)
        for field in ("name", "role", "description", "instructions"):
            if not isinstance(agent.get(field), str):
                return False
        for field in ("enabled", "local_module_available", "module_ready"):
            if type(agent.get(field)) is not bool:
                return False
        required = agent.get("required_secrets")
        if not isinstance(required, list) or len(required) > 32:
            return False
        for secret in required:
            if not isinstance(secret, dict) or set(secret) != {"name", "placeholder", "label"}:
                return False
            name = secret.get("name")
            if not isinstance(name, str) or not AGENT_SECRET_NAME_RE.fullmatch(name):
                return False
            if secret.get("placeholder") != "{{" + name + "}}":
                return False
            if not isinstance(secret.get("label"), str):
                return False
        if fields == _CURRENT_AGENT_FIELDS:
            if type(agent.get("secret_references_present")) is not bool:
                return False
            if agent.get("module_status") not in _MODULE_STATUSES:
                return False
    return True



def agent_instance_catalog_path(installation_id: object) -> str:
    """Return the independent registry path for one portable installation."""
    value = str(installation_id or "").strip().lower()
    if not INSTALLATION_ID_RE.fullmatch(value):
        raise ValueError("Недопустимый ID установки Cloud Agent.")
    return f"{AGENT_INSTANCE_CATALOG_DIR}/{value}.json"


def build_agent_instance_catalog(
    cloud_config: dict,
    installation_id: object,
    *,
    updated_at: str,
    agents_root: Path | None = None,
) -> dict:
    """Build a credential-free catalog owned by exactly one installation."""
    value = str(installation_id or "").strip().lower()
    if not INSTALLATION_ID_RE.fullmatch(value):
        raise ValueError("Недопустимый ID установки Cloud Agent.")
    local_catalog = build_agent_catalog(cloud_config or {}, agents_root=agents_root)
    return {
        "schema": AGENT_INSTANCE_CATALOG_SCHEMA,
        "catalog_version": 1,
        "managed_by": AGENT_CATALOG_MANAGED_BY,
        "installation_id": value,
        "installation_label": f"Установка {value[:8]}",
        "updated_at": str(updated_at or ""),
        "agents": local_catalog["agents"],
        "tombstones": normalize_agent_tombstones((cloud_config or {}).get("agent_tombstones")),
    }


def is_managed_agent_instance_catalog(content: str, installation_id: object | None = None) -> bool:
    """Recognize only the exact instance-catalog shape before replacing a remote file."""
    try:
        document = json.loads(content)
    except (TypeError, ValueError):
        return False
    if not isinstance(document, dict):
        return False
    expected_fields = {
        "schema", "catalog_version", "managed_by", "installation_id",
        "installation_label", "updated_at", "agents", "tombstones",
    }
    value = str(document.get("installation_id") or "").strip().lower()
    if (
        set(document) != expected_fields
        or document.get("schema") != AGENT_INSTANCE_CATALOG_SCHEMA
        or type(document.get("catalog_version")) is not int
        or document.get("catalog_version") != 1
        or document.get("managed_by") != AGENT_CATALOG_MANAGED_BY
        or not INSTALLATION_ID_RE.fullmatch(value)
        or (installation_id is not None and value != str(installation_id).strip().lower())
        or not isinstance(document.get("installation_label"), str)
        or not isinstance(document.get("updated_at"), str)
        or not isinstance(document.get("agents"), list)
        or not isinstance(document.get("tombstones"), list)
    ):
        return False
    legacy_shape = {
        "schema": AGENT_CATALOG_SCHEMA,
        "catalog_version": 1,
        "managed_by": AGENT_CATALOG_MANAGED_BY,
        "agents": document["agents"],
    }
    if not is_managed_agent_catalog(json.dumps(legacy_shape, ensure_ascii=False)):
        return False
    try:
        return normalize_agent_tombstones(document["tombstones"]) == document["tombstones"]
    except (TypeError, ValueError):
        return False


def is_current_agent_instance_catalog(
    content: str,
    desired_catalog: dict,
    *,
    now: datetime | None = None,
    heartbeat_seconds: int = 86400,
) -> bool:
    """Check content equality and require a daily heartbeat from a live installation."""
    if not is_managed_agent_instance_catalog(
        content, desired_catalog.get("installation_id")
    ):
        return False
    try:
        current = json.loads(content)
        current_time = datetime.fromisoformat(
            str(current.get("updated_at") or "").replace("Z", "+00:00")
        )
        if current_time.tzinfo is None:
            current_time = current_time.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return False
    expected = dict(desired_catalog)
    actual = dict(current)
    expected.pop("updated_at", None)
    actual.pop("updated_at", None)
    if actual != expected:
        return False
    reference = now or datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    age = (reference - current_time).total_seconds()
    return 0 <= age < max(60, int(heartbeat_seconds))


def serialize_agent_catalog(catalog: dict) -> tuple[str, str]:
    """Serialize deterministically and return its SHA-256 revision."""
    payload = json.dumps(catalog, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    revision = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return payload, revision
