from __future__ import annotations

import json
from pathlib import Path

from app.cloud_agent.agent_catalog import (
    AGENT_CATALOG_SCHEMA,
    AGENT_INSTANCE_CATALOG_SCHEMA,
    agent_instance_catalog_path,
    build_agent_instance_catalog,
    is_managed_agent_instance_catalog,
    is_current_agent_instance_catalog,
    build_agent_catalog,
    serialize_agent_catalog,
    is_managed_agent_catalog,
)
from app.core.agent_workspace import ensure_agent_workspace


def _profile():
    return {
        "id": "deepseek",
        "name": "DeepSeek",
        "role": "API and code analysis",
        "description": "Local DeepSeek API agent",
        "instructions": "Use {{DEEPSEEK_API_KEY}} for authorized requests.",
        "enabled": True,
        "secrets": [{
            "name": "DEEPSEEK_API_KEY",
            "placeholder": "{{DEEPSEEK_API_KEY}}",
            "label": "DeepSeek API key",
            "reference": "vault:v1:" + "a" * 32,
        }],
    }


def test_public_catalog_includes_instructions_and_placeholders_but_never_secret_references_or_values(tmp_path: Path):
    ensure_agent_workspace("deepseek", root=tmp_path)
    catalog = build_agent_catalog({"agents": [_profile()]}, agents_root=tmp_path)
    assert catalog["schema"] == AGENT_CATALOG_SCHEMA
    assert catalog["agents"][0]["id"] == "deepseek"
    assert catalog["agents"][0]["enabled"] is True
    assert catalog["agents"][0]["local_module_available"] is True
    assert catalog["agents"][0]["module_ready"] is False
    assert catalog["agents"][0]["module_status"] == "not_implemented"
    assert catalog["agents"][0]["secret_references_present"] is True
    assert catalog["managed_by"] == "Cloud Agent"
    assert catalog["agents"][0]["required_secrets"] == [{
        "name": "DEEPSEEK_API_KEY",
        "placeholder": "{{DEEPSEEK_API_KEY}}",
        "label": "DeepSeek API key",
    }]
    encoded = json.dumps(catalog, ensure_ascii=False)
    assert "vault:v1:" not in encoded
    assert "local-test-secret" not in encoded
    assert "api_key_value" not in encoded


def test_catalog_reflects_disabled_and_deleted_agents(tmp_path: Path):
    ensure_agent_workspace("deepseek", root=tmp_path)
    disabled = _profile()
    disabled["enabled"] = False
    catalog = build_agent_catalog({"agents": [disabled]}, agents_root=tmp_path)
    assert catalog["agents"][0]["enabled"] is False
    empty = build_agent_catalog({"agents": []}, agents_root=tmp_path)
    assert empty["agents"] == []


def test_catalog_serialization_is_deterministic():
    catalog = {"schema": AGENT_CATALOG_SCHEMA, "catalog_version": 1, "agents": []}
    first, revision_one = serialize_agent_catalog(catalog)
    second, revision_two = serialize_agent_catalog(catalog)
    assert first == second
    assert revision_one == revision_two
    assert first.endswith("\n")


def test_catalog_marks_implemented_local_module_as_ready(tmp_path: Path):
    folder = ensure_agent_workspace("deepseek", root=tmp_path)
    (folder / "agent.py").write_text(
        "def run(context):\n    return {'status': 'ok'}\n",
        encoding="utf-8",
    )
    catalog = build_agent_catalog({"agents": [_profile()]}, agents_root=tmp_path)
    assert catalog["agents"][0]["local_module_available"] is True
    assert catalog["agents"][0]["module_ready"] is True
    assert catalog["agents"][0]["module_status"] == "ready_static"



def test_managed_catalog_detector_accepts_legacy_and_current_formats():
    catalog = {
        "schema": AGENT_CATALOG_SCHEMA,
        "catalog_version": 1,
        "agents": [],
    }
    assert is_managed_agent_catalog(json.dumps(catalog))
    current = {**catalog, "managed_by": "Cloud Agent"}
    assert is_managed_agent_catalog(json.dumps(current))
    assert not is_managed_agent_catalog(json.dumps({**current, "custom": "keep me"}))
    assert not is_managed_agent_catalog(json.dumps({**current, "managed_by": "someone else"}))



def test_catalog_rejects_local_module_with_incompatible_run_signature(tmp_path: Path):
    folder = ensure_agent_workspace("deepseek", root=tmp_path)
    (folder / "agent.py").write_text(
        "def run():\n    return {'status': 'ok'}\n",
        encoding="utf-8",
    )
    catalog = build_agent_catalog({"agents": [_profile()]}, agents_root=tmp_path)
    assert catalog["agents"][0]["local_module_available"] is True
    assert catalog["agents"][0]["module_ready"] is False
    assert catalog["agents"][0]["module_status"] == "invalid_entrypoint_signature"



def test_instance_catalog_has_its_own_identity_and_only_safe_deletion_markers(tmp_path: Path):
    ensure_agent_workspace("deepseek", root=tmp_path)
    installation_id = "a" * 32
    catalog = build_agent_instance_catalog(
        {
            "agents": [_profile()],
            "agent_tombstones": [
                {"id": "deleted-agent", "deleted_at": "2026-11-24T12:00:00Z"}
            ],
        },
        installation_id,
        updated_at="2026-11-25T12:00:00Z",
        agents_root=tmp_path,
    )
    assert catalog["schema"] == AGENT_INSTANCE_CATALOG_SCHEMA
    assert catalog["installation_id"] == installation_id
    assert catalog["agents"][0]["id"] == "deepseek"
    assert catalog["tombstones"] == [
        {"id": "deleted-agent", "deleted_at": "2026-11-24T12:00:00Z"}
    ]
    assert agent_instance_catalog_path(installation_id) == f"agents/instances/{installation_id}.json"
    encoded = json.dumps(catalog, ensure_ascii=False)
    assert "vault:v1:" not in encoded


def test_instance_catalog_detector_and_daily_heartbeat(tmp_path: Path):
    catalog = build_agent_instance_catalog(
        {"agents": [], "agent_tombstones": []},
        "b" * 32,
        updated_at="2026-11-25T12:00:00Z",
        agents_root=tmp_path,
    )
    payload, _ = serialize_agent_catalog(catalog)
    assert is_managed_agent_instance_catalog(payload, "b" * 32)
    assert is_current_agent_instance_catalog(
        payload,
        catalog,
        now=__import__("datetime").datetime(2026, 11, 25, 13, 0, tzinfo=__import__("datetime").timezone.utc),
    )
    assert not is_current_agent_instance_catalog(
        payload,
        catalog,
        now=__import__("datetime").datetime(2026, 11, 27, 13, 0, tzinfo=__import__("datetime").timezone.utc),
    )
    assert not is_managed_agent_instance_catalog(payload, "c" * 32)


def test_instance_catalog_rejects_unknown_remote_file_shape():
    assert not is_managed_agent_instance_catalog('{"custom":"keep"}', "b" * 32)
