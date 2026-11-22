from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from app.core import agent_package
from app.core.agent_package import (
    AgentPackageError,
    export_agent_package,
    extract_agent_package,
    inspect_agent_package,
)


def _profile():
    return {
        "id": "portable-agent",
        "name": "Переносимый агент",
        "role": "Работа с API",
        "description": "Тестовый профиль",
        "instructions": "Используй {{SERVICE_API_KEY}} из локального хранилища.",
        "enabled": True,
        "secrets": [{
            "name": "SERVICE_API_KEY",
            "placeholder": "{{SERVICE_API_KEY}}",
            "label": "SERVICE_API_KEY",
            "reference": "vault:v1:" + "a" * 32,
        }],
    }


def test_export_package_contains_profile_and_workspace_but_not_secret_values(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(agent_package, "unprotect_secret", lambda _reference: "local-secret-value-123")
    workspace = tmp_path / "agents" / "portable-agent"
    workspace.mkdir(parents=True)
    (workspace / "agent.py").write_text("def run(context):\n    return {'ok': True}\n", encoding="utf-8")
    (workspace / "helper.py").write_text("VALUE = 42\n", encoding="utf-8")
    (workspace / ".env").write_text("SERVICE_API_KEY=local-secret-value-123\n", encoding="utf-8")
    (workspace / "secrets.vault").write_text("not for export", encoding="utf-8")

    output = export_agent_package(_profile(), workspace, tmp_path / "portable-agent.cagent")
    details = inspect_agent_package(output)

    assert details["agent"]["id"] == "portable-agent"
    assert details["file_count"] == 2
    assert {item["path"] for item in details["files"]} == {"agent.py", "helper.py"}
    raw = output.read_bytes()
    assert b"local-secret-value-123" not in raw
    assert b"vault:v1:" not in raw


def test_import_package_restores_files_without_secret_references_and_disables_agent(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(agent_package, "unprotect_secret", lambda _reference: "not-used")
    workspace = tmp_path / "source"
    workspace.mkdir()
    (workspace / "agent.py").write_text("def run(context):\n    return {'ready': True}\n", encoding="utf-8")
    package = export_agent_package(_profile(), workspace, tmp_path / "agent.cagent")

    installed = extract_agent_package(package, tmp_path / "installed")
    target = tmp_path / "installed" / "portable-agent"

    assert installed["enabled"] is False
    assert installed["secrets"][0]["reference"] == ""
    assert (target / "agent.py").is_file()
    assert (target / "agent.py").read_text(encoding="utf-8").startswith("def run(context):")


def test_import_can_reuse_existing_local_secret_refs_on_same_computer(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(agent_package, "unprotect_secret", lambda _reference: "local-secret-value-123")
    workspace = tmp_path / "source"
    workspace.mkdir()
    (workspace / "agent.py").write_text("def run(context):\n    return {}\n", encoding="utf-8")
    package = export_agent_package(_profile(), workspace, tmp_path / "agent.cagent")

    installed = extract_agent_package(
        package,
        tmp_path / "installed",
        preserve_secret_refs={"SERVICE_API_KEY": "vault:v1:" + "b" * 32},
    )

    assert installed["enabled"] is True
    assert installed["secrets"][0]["reference"] == "vault:v1:" + "b" * 32


def test_package_inspection_rejects_archive_path_traversal(tmp_path: Path):
    archive = tmp_path / "bad.cagent"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("../outside.txt", "blocked")

    with pytest.raises(AgentPackageError, match="Небезопасный путь"):
        inspect_agent_package(archive)


def test_package_import_refuses_to_overwrite_existing_workspace(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(agent_package, "unprotect_secret", lambda _reference: "local-secret-value-123")
    workspace = tmp_path / "source"
    workspace.mkdir()
    (workspace / "agent.py").write_text("def run(context):\n    return {}\n", encoding="utf-8")
    package = export_agent_package(_profile(), workspace, tmp_path / "agent.cagent")
    target_root = tmp_path / "installed"
    (target_root / "portable-agent").mkdir(parents=True)

    with pytest.raises(FileExistsError):
        extract_agent_package(package, target_root)



def test_export_rejects_hardcoded_credentials_in_agent_source(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(agent_package, "unprotect_secret", lambda _reference: "not-this-value")
    workspace = tmp_path / "source"
    workspace.mkdir()
    (workspace / "agent.py").write_text(
        'API_KEY = "hardcoded-test-api-secret-value"\ndef run(context):\n    return {}\n',
        encoding="utf-8",
    )

    with pytest.raises(AgentPackageError, match="похожее на встроенный ключ"):
        export_agent_package(_profile(), workspace, tmp_path / "agent.cagent")


def test_package_inspection_rejects_files_outside_the_declared_workspace(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(agent_package, "unprotect_secret", lambda _reference: "local-secret-value-123")
    workspace = tmp_path / "source"
    workspace.mkdir()
    (workspace / "agent.py").write_text("def run(context):\n    return {}\n", encoding="utf-8")
    package = export_agent_package(_profile(), workspace, tmp_path / "agent.cagent")

    modified = tmp_path / "extra-file.cagent"
    with zipfile.ZipFile(package, "r") as source, zipfile.ZipFile(modified, "w") as target:
        for item in source.infolist():
            target.writestr(item.filename, source.read(item.filename))
        target.writestr("secrets.vault", "this file must be rejected")
    with pytest.raises(AgentPackageError, match="вне разрешённой структуры"):
        inspect_agent_package(modified)
