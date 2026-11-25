from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.cloud_agent.agent import CloudAgent, _redact_secret_values
from app.cloud_agent.github_client import GitHubError
from app.core.secret_store import configure_default_vault, lock_vault


class FakeConfig:
    def __init__(self, cloud):
        self.cloud = cloud
    def snapshot(self):
        return {"cloud_agent": self.cloud}


class FakeGitHub:
    def __init__(self, existing=None):
        self.existing = existing
        self.writes = {}
    def read_text(self, path):
        if path != "agents/catalog.json":
            raise AssertionError(path)
        if self.existing is None:
            raise GitHubError("not found")
        return self.existing, "existing-sha"
    def write_text(self, path, content, message, sha=None):
        self.writes[path] = {"content": content, "sha": sha, "message": message}


def _profile():
    return {
        "id": "ftp",
        "name": "FTP",
        "role": "FTP file transfer",
        "description": "Transfers files to the configured FTP server.",
        "instructions": "Use {{FTP_PASSWORD}} locally.",
        "enabled": True,
        "secrets": [{
            "name": "FTP_PASSWORD",
            "placeholder": "{{FTP_PASSWORD}}",
            "label": "FTP password",
            "reference": "vault:v1:" + "c" * 32,
        }],
    }


def test_catalog_sync_creates_public_file_and_never_writes_secret_reference(tmp_path: Path, monkeypatch):
    import app.core.agent_workspace as workspace_module
    import app.cloud_agent.agent_catalog as catalog_module
    import app.cloud_agent.agent as agent_module

    # This profile uses a fake vault reference; provide a local-only test value
    # without requiring the real application vault to be unlocked in CI.
    monkeypatch.setattr(agent_module, "unprotect_secret", lambda _reference: "local-test-secret")
    monkeypatch.setattr(workspace_module, "AGENTS_ROOT", tmp_path / "agents")
    monkeypatch.setattr(catalog_module, "AGENTS_ROOT", tmp_path / "agents")
    agent = object.__new__(CloudAgent)
    agent.config = FakeConfig({"agents": [_profile()]})
    agent.github = FakeGitHub()
    agent.repository = "owner/queue"
    agent.streams = [{
        "id": "site_shop", "name": "Магазин",
        "repository": "owner/queue", "branch": "main", "client": agent.github,
    }]
    agent.branch = "main"
    agent._last_agent_catalog_revision = ""
    statuses = []
    agent._status = statuses.append

    assert agent._sync_agent_catalog() is True
    saved = agent.github.writes["agents/catalog.json"]["content"]
    catalog = json.loads(saved)
    assert catalog["agents"][0]["id"] == "ftp"
    assert catalog["agents"][0]["module_ready"] is False
    assert "vault:v1:" not in saved
    assert "FTP_PASSWORD" in saved
    assert agent.github.writes["agents/catalog.json"]["sha"] is None
    assert statuses


def test_catalog_sync_skips_write_when_revision_is_unchanged(tmp_path: Path, monkeypatch):
    import app.core.agent_workspace as workspace_module
    import app.cloud_agent.agent_catalog as catalog_module
    from app.cloud_agent.agent_catalog import build_agent_catalog, serialize_agent_catalog

    monkeypatch.setattr(workspace_module, "AGENTS_ROOT", tmp_path / "agents")
    monkeypatch.setattr(catalog_module, "AGENTS_ROOT", tmp_path / "agents")
    agent = object.__new__(CloudAgent)
    agent.config = FakeConfig({"agents": []})
    catalog = build_agent_catalog({"agents": []}, agents_root=tmp_path / "agents")
    payload, revision = serialize_agent_catalog(catalog)
    agent.github = FakeGitHub(existing=payload)
    agent.repository = "owner/queue"
    agent.streams = [{
        "id": "site_shop", "name": "Магазин",
        "repository": "owner/queue", "branch": "main", "client": agent.github,
    }]
    agent.branch = "main"
    agent._last_agent_catalog_revision = ""
    agent._status = lambda _message: None
    assert agent._sync_agent_catalog() is False
    assert agent.github.writes == {}
    assert agent._last_agent_catalog_revisions["owner/queue@main"] == revision




def test_catalog_sync_never_overwrites_an_existing_different_user_file(tmp_path: Path, monkeypatch):
    import app.core.agent_workspace as workspace_module
    import app.cloud_agent.agent_catalog as catalog_module

    monkeypatch.setattr(workspace_module, "AGENTS_ROOT", tmp_path / "agents")
    monkeypatch.setattr(catalog_module, "AGENTS_ROOT", tmp_path / "agents")
    agent = object.__new__(CloudAgent)
    agent.config = FakeConfig({"agents": []})
    original = json.dumps({"custom": "site data"})
    agent.github = FakeGitHub(existing=original)
    agent.repository = "owner/queue"
    agent.branch = "main"
    agent.streams = [{
        "id": "site_shop", "name": "Магазин",
        "repository": "owner/queue", "branch": "main", "client": agent.github,
    }]
    agent._last_agent_catalog_revisions = {}
    statuses = []
    agent._status = statuses.append

    assert agent._sync_agent_catalog() is False
    assert agent.github.writes == {}
    assert any("оставлен без изменений" in item for item in statuses)

def test_secret_redaction_recurses_through_report_fields():
    value = {
        "stdout": "request used super-secret-value",
        "nested": [{"message": "super-secret-value rejected"}],
    }
    clean = _redact_secret_values(value, ["super-secret-value"])
    assert clean["stdout"] == "request used [REDACTED]"
    assert clean["nested"][0]["message"] == "[REDACTED] rejected"


def test_artifact_text_is_redacted_before_upload_and_binary_secret_is_skipped(tmp_path: Path):
    output = tmp_path / "output"
    output.mkdir()
    (output / "response.txt").write_text("token=super-secret-value", encoding="utf-8")
    (output / "archive.bin").write_bytes(b"\x00super-secret-value\xff")

    class FakeGitHub:
        def __init__(self):
            self.files = {}
        def write_files(self, files, message, progress=None):
            self.files.update(files)

    agent = object.__new__(CloudAgent)
    agent.github = FakeGitHub()
    agent._progress = lambda *_args, **_kwargs: None
    metadata, warnings = agent._collect_and_upload_outputs(
        "job123", output, secret_values=["super-secret-value"]
    )
    assert len(metadata) == 1
    assert agent.github.files["artifacts/job123/response.txt"] == b"token=[REDACTED]"
    assert "archive.bin" not in [item["name"] for item in metadata]
    assert any("бинарный формат" in item for item in warnings)



def test_catalog_sync_updates_existing_legacy_catalog_and_ignores_stale_revision_cache(tmp_path: Path, monkeypatch):
    import app.core.agent_workspace as workspace_module
    import app.cloud_agent.agent_catalog as catalog_module
    import app.cloud_agent.agent as agent_module
    from app.cloud_agent.agent_catalog import build_agent_catalog, serialize_agent_catalog

    monkeypatch.setattr(agent_module, "unprotect_secret", lambda _reference: "local-test-secret")
    monkeypatch.setattr(workspace_module, "AGENTS_ROOT", tmp_path / "agents")
    monkeypatch.setattr(catalog_module, "AGENTS_ROOT", tmp_path / "agents")

    from app.core.agent_workspace import ensure_agent_workspace
    ensure_agent_workspace("ftp", root=tmp_path / "agents")

    old_profile = _profile()
    old_profile["enabled"] = False
    legacy = build_agent_catalog({"agents": [old_profile]}, agents_root=tmp_path / "agents")
    legacy.pop("managed_by")
    for item in legacy["agents"]:
        item.pop("secret_references_present")
        item.pop("module_status")
    original = json.dumps(legacy, ensure_ascii=False, indent=2) + "\n"

    local_catalog = build_agent_catalog({"agents": [_profile()]}, agents_root=tmp_path / "agents")
    _local_payload, local_revision = serialize_agent_catalog(local_catalog)

    agent = object.__new__(CloudAgent)
    agent.config = FakeConfig({"agents": [_profile()]})
    agent.github = FakeGitHub(existing=original)
    agent.repository = "owner/queue"
    agent.branch = "main"
    agent.streams = [{
        "id": "site_shop", "name": "Магазин",
        "repository": "owner/queue", "branch": "main", "client": agent.github,
    }]
    # A stale cache must not suppress a read and repair of the remote catalog.
    agent._last_agent_catalog_revisions = {"owner/queue@main": local_revision}
    agent._status = lambda _message: None

    assert agent._sync_agent_catalog() is True
    written = agent.github.writes["agents/catalog.json"]
    saved = json.loads(written["content"])
    assert saved["agents"][0]["enabled"] is True
    assert saved["managed_by"] == "Cloud Agent"
    assert saved["agents"][0]["module_status"] == "not_implemented"
    assert written["sha"] == "existing-sha"


def test_catalog_sync_continues_after_one_stream_fails(tmp_path: Path, monkeypatch):
    import app.core.agent_workspace as workspace_module
    import app.cloud_agent.agent_catalog as catalog_module
    import app.cloud_agent.agent as agent_module

    monkeypatch.setattr(agent_module, "unprotect_secret", lambda _reference: "local-test-secret")
    monkeypatch.setattr(workspace_module, "AGENTS_ROOT", tmp_path / "agents")
    monkeypatch.setattr(catalog_module, "AGENTS_ROOT", tmp_path / "agents")

    class FailingGitHub(FakeGitHub):
        def read_text(self, path):
            raise GitHubError("403 Forbidden")

    first = FailingGitHub()
    second = FakeGitHub()
    agent = object.__new__(CloudAgent)
    agent.config = FakeConfig({"agents": [_profile()]})
    agent.repository = "owner/queue-one"
    agent.branch = "main"
    agent.streams = [
        {
            "id": "site_one", "name": "First",
            "repository": "owner/queue-one", "branch": "main", "client": first,
        },
        {
            "id": "site_two", "name": "Second",
            "repository": "owner/queue-two", "branch": "main", "client": second,
        },
    ]
    statuses = []
    agent._status = statuses.append

    assert agent._sync_agent_catalog() is True
    assert "agents/catalog.json" not in first.writes
    assert "agents/catalog.json" in second.writes
    assert any("owner/queue-one" in item and "403 Forbidden" in item for item in statuses)



def test_catalog_sync_skips_one_profile_with_unavailable_secret_and_publishes_healthy_agents(tmp_path: Path, monkeypatch):
    import app.core.agent_workspace as workspace_module
    import app.cloud_agent.agent_catalog as catalog_module
    import app.cloud_agent.agent as agent_module

    monkeypatch.setattr(workspace_module, "AGENTS_ROOT", tmp_path / "agents")
    monkeypatch.setattr(catalog_module, "AGENTS_ROOT", tmp_path / "agents")

    broken = _profile()
    broken["id"] = "broken"
    broken["name"] = "Broken profile"
    broken["secrets"][0]["reference"] = "vault:v1:" + "d" * 32

    def fake_unprotect(reference):
        if reference.endswith("d" * 32):
            raise RuntimeError("secret reference is unavailable")
        return "local-test-secret"

    monkeypatch.setattr(agent_module, "unprotect_secret", fake_unprotect)

    from app.core.agent_workspace import ensure_agent_workspace
    ensure_agent_workspace("broken", root=tmp_path / "agents")
    ensure_agent_workspace("ftp", root=tmp_path / "agents")

    github = FakeGitHub()
    agent = object.__new__(CloudAgent)
    agent.config = FakeConfig({"agents": [broken, _profile()]})
    agent.repository = "owner/queue"
    agent.branch = "main"
    agent.streams = [{
        "id": "site_shop", "name": "Shop",
        "repository": "owner/queue", "branch": "main", "client": github,
    }]
    statuses = []
    agent._status = statuses.append

    assert agent._sync_agent_catalog() is True
    catalog = json.loads(github.writes["agents/catalog.json"]["content"])
    assert [item["id"] for item in catalog["agents"]] == ["ftp"]
    assert any("broken" in item and "secret reference is unavailable" in item for item in statuses)
