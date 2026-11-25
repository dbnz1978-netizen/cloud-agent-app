from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.cloud_agent.agent import CloudAgent, _redact_secret_values
from app.cloud_agent.github_client import GitHubError


class FakeConfig:
    def __init__(self, cloud):
        self.cloud = cloud

    def snapshot(self):
        return {"cloud_agent": self.cloud}


class FakeGitHub:
    def __init__(self, files=None, *, fail=False):
        self.files = files if files is not None else {}
        self.fail = fail
        self.writes = {}

    def read_text(self, path):
        if self.fail:
            raise GitHubError("403 Forbidden")
        if path not in self.files:
            raise GitHubError("404 Not Found")
        value = self.files[path]
        if isinstance(value, tuple):
            return value
        return value, "sha-" + path

    def write_text(self, path, content, message, sha=None):
        self.writes[path] = {"content": content, "sha": sha, "message": message}
        self.files[path] = (content, "written-" + path)

    def write_text_upsert(self, path, content, message):
        try:
            _existing, sha = self.read_text(path)
        except GitHubError as exc:
            if "not found" not in str(exc).casefold() and "404" not in str(exc):
                raise
            sha = None
        return self.write_text(path, content, message, sha=sha)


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


def _agent(config, github, statuses=None):
    agent = object.__new__(CloudAgent)
    agent.config = FakeConfig(config)
    agent.github = github
    agent.repository = "owner/queue"
    agent.branch = "main"
    agent.streams = [{
        "id": "site_shop", "name": "Магазин",
        "repository": "owner/queue", "branch": "main", "client": github,
    }]
    agent._status = (statuses if statuses is not None else []).append
    return agent


def _installation_config(installation_id, agents=None, tombstones=None):
    return {
        "installation_id": installation_id,
        "agents": list(agents or []),
        "agent_tombstones": list(tombstones or []),
    }


def test_catalog_sync_publishes_private_installation_file_without_secret_data(tmp_path: Path, monkeypatch):
    import app.core.agent_workspace as workspace_module
    import app.cloud_agent.agent_catalog as catalog_module
    import app.cloud_agent.agent as agent_module

    monkeypatch.setattr(agent_module, "unprotect_secret", lambda _reference: "local-test-secret")
    monkeypatch.setattr(workspace_module, "AGENTS_ROOT", tmp_path / "agents")
    monkeypatch.setattr(catalog_module, "AGENTS_ROOT", tmp_path / "agents")

    installation_id = "1" * 32
    github = FakeGitHub()
    statuses = []
    agent = _agent(_installation_config(installation_id, [_profile()], [
        {"id": "old-agent", "deleted_at": "2026-11-24T12:00:00Z"},
    ]), github, statuses)

    assert agent._sync_agent_catalog() is True
    instance_path = f"agents/instances/{installation_id}.json"
    saved = github.writes[instance_path]["content"]
    catalog = json.loads(saved)
    assert catalog["schema"] == "cloud-agent-agent-instance/v1"
    assert catalog["installation_id"] == installation_id
    assert catalog["installation_label"] == f"Установка {installation_id[:8]}"
    assert catalog["agents"][0]["id"] == "ftp"
    assert catalog["agents"][0]["module_ready"] is False
    assert catalog["tombstones"] == [
        {"id": "old-agent", "deleted_at": "2026-11-24T12:00:00Z"}
    ]
    assert "vault:v1:" not in saved
    assert "local-test-secret" not in saved
    assert "FTP_PASSWORD" in saved
    assert "agents/catalog.json" not in github.writes
    assert statuses


def test_catalog_sync_uses_daily_heartbeat_instead_of_writing_every_poll(tmp_path: Path, monkeypatch):
    import app.core.agent_workspace as workspace_module
    import app.cloud_agent.agent_catalog as catalog_module

    monkeypatch.setattr(workspace_module, "AGENTS_ROOT", tmp_path / "agents")
    monkeypatch.setattr(catalog_module, "AGENTS_ROOT", tmp_path / "agents")

    installation_id = "2" * 32
    github = FakeGitHub()
    cloud = _installation_config(installation_id, [])
    first = _agent(cloud, github)
    assert first._sync_agent_catalog() is True
    assert len(github.writes) == 1

    second = _agent(cloud, github)
    assert second._sync_agent_catalog() is False
    assert len(github.writes) == 1


def test_two_installations_keep_independent_catalogs_in_the_same_repository(tmp_path: Path, monkeypatch):
    import app.core.agent_workspace as workspace_module
    import app.cloud_agent.agent_catalog as catalog_module
    import app.cloud_agent.agent as agent_module

    monkeypatch.setattr(agent_module, "unprotect_secret", lambda _reference: "local-test-secret")

    monkeypatch.setattr(workspace_module, "AGENTS_ROOT", tmp_path / "agents")
    monkeypatch.setattr(catalog_module, "AGENTS_ROOT", tmp_path / "agents")

    shared_files = {}
    first_id = "3" * 32
    second_id = "4" * 32
    first_profile = _profile()
    second_profile = {**_profile(), "id": "image-agent", "name": "Image agent"}
    first = _agent(_installation_config(first_id, [first_profile]), FakeGitHub(shared_files))
    second = _agent(_installation_config(second_id, [second_profile]), FakeGitHub(shared_files))

    assert first._sync_agent_catalog() is True
    assert second._sync_agent_catalog() is True
    first_path = f"agents/instances/{first_id}.json"
    second_path = f"agents/instances/{second_id}.json"
    assert first_path in shared_files
    assert second_path in shared_files
    assert json.loads(shared_files[first_path][0])["agents"][0]["id"] == "ftp"
    assert json.loads(shared_files[second_path][0])["agents"][0]["id"] == "image-agent"


def test_catalog_sync_clears_old_shared_catalog_without_touching_other_files(tmp_path: Path, monkeypatch):
    import app.core.agent_workspace as workspace_module
    import app.cloud_agent.agent_catalog as catalog_module
    from app.cloud_agent.agent_catalog import build_agent_catalog, serialize_agent_catalog

    monkeypatch.setattr(workspace_module, "AGENTS_ROOT", tmp_path / "agents")
    monkeypatch.setattr(catalog_module, "AGENTS_ROOT", tmp_path / "agents")

    old_catalog = build_agent_catalog({"agents": [_profile()]}, agents_root=tmp_path / "agents")
    legacy_payload, _ = serialize_agent_catalog(old_catalog)
    files = {
        "agents/catalog.json": (legacy_payload, "legacy-sha"),
        "custom/user-file.json": ('{"keep":true}', "user-sha"),
    }
    installation_id = "5" * 32
    github = FakeGitHub(files)
    agent = _agent(_installation_config(installation_id, [_profile()]), github)

    assert agent._sync_agent_catalog() is True
    legacy = json.loads(files["agents/catalog.json"][0])
    assert legacy["agents"] == []
    assert legacy["managed_by"] == "Cloud Agent"
    assert files["custom/user-file.json"] == ('{"keep":true}', "user-sha")
    assert f"agents/instances/{installation_id}.json" in files


def test_catalog_sync_never_overwrites_an_unrecognized_instance_file(tmp_path: Path, monkeypatch):
    import app.core.agent_workspace as workspace_module
    import app.cloud_agent.agent_catalog as catalog_module

    monkeypatch.setattr(workspace_module, "AGENTS_ROOT", tmp_path / "agents")
    monkeypatch.setattr(catalog_module, "AGENTS_ROOT", tmp_path / "agents")

    installation_id = "6" * 32
    path = f"agents/instances/{installation_id}.json"
    original = '{"custom":"site data"}'
    files = {path: (original, "user-sha")}
    statuses = []
    agent = _agent(_installation_config(installation_id), FakeGitHub(files), statuses)

    assert agent._sync_agent_catalog() is False
    assert files[path] == (original, "user-sha")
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


def test_catalog_sync_continues_after_one_stream_fails(tmp_path: Path, monkeypatch):
    import app.core.agent_workspace as workspace_module
    import app.cloud_agent.agent_catalog as catalog_module

    monkeypatch.setattr(workspace_module, "AGENTS_ROOT", tmp_path / "agents")
    monkeypatch.setattr(catalog_module, "AGENTS_ROOT", tmp_path / "agents")

    first = FakeGitHub(fail=True)
    second = FakeGitHub()
    installation_id = "7" * 32
    agent = _agent(_installation_config(installation_id, [_profile()]), first)
    agent.streams.append({
        "id": "site_two", "name": "Second",
        "repository": "owner/queue-two", "branch": "main", "client": second,
    })
    statuses = []
    agent._status = statuses.append

    assert agent._sync_agent_catalog() is True
    assert not first.writes
    assert f"agents/instances/{installation_id}.json" in second.writes
    assert any("owner/queue" in item and "403 Forbidden" in item for item in statuses)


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

    installation_id = "8" * 32
    github = FakeGitHub()
    statuses = []
    agent = _agent(_installation_config(installation_id, [broken, _profile()]), github, statuses)

    assert agent._sync_agent_catalog() is True
    catalog = json.loads(github.writes[f"agents/instances/{installation_id}.json"]["content"])
    assert [item["id"] for item in catalog["agents"]] == ["ftp"]
    assert any("broken" in item and "secret reference is unavailable" in item for item in statuses)
