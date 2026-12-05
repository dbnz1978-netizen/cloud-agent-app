from __future__ import annotations

import json
import zipfile
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.updater import installer
from app.updater.cli import main as updater_cli_main
from app.updater.client import UpdateClient, UpdateError
from app.updater.installer import InstallerError, apply_update
from app.updater.manifest import ManifestError, is_newer_version, parse_manifest


def _manifest_document():
    return {
        "schema": "cloud-agent-update-manifest/v2",
        "product": "CloudAgent",
        "channel": "stable",
        "latest_version": "1.3.0",
        "minimum_updater_version": "1.0.0",
        "minimum_version": "1.3.0",
        "published_at": "2026-11-20T00:00:00Z",
        "release_notes": "Исправления и улучшения.",
        "release_url": "https://github.com/dbnz1978-netizen/cloud-agent-app/releases/tag/v1.3.0",
        "packages": {
            "python": {"asset_id": 101, "filename": "CloudAgent_Python_Source_v1.3.0.zip", "size_bytes": 100, "sha256": "a" * 64},
            "windows-x64": {"asset_id": 102, "filename": "CloudAgent_Windows_x64_v1.3.0.zip", "size_bytes": 200, "sha256": "b" * 64},
            "updater": {"asset_id": 103, "filename": "CloudAgentUpdater.exe", "size_bytes": 300, "sha256": "c" * 64},
        },
    }


def test_unsigned_manifest_sanitizes_private_source_metadata():
    document = _manifest_document()
    document["release_notes"] = (
        "Исправления by @dbnz1978-netizen in "
        "https://github.com/dbnz1978-netizen/cloud-agent-app/pull/30\\n"
        "Full Changelog: https://github.com/dbnz1978-netizen/cloud-agent-app/compare/v1.17.0...v1.17.1"
    )
    manifest = parse_manifest(document)
    assert manifest.version == "1.3.0"
    assert manifest.minimum_version == "1.3.0"
    assert manifest.packages["python"].asset_id == 101
    assert manifest.packages["updater"].filename == "CloudAgentUpdater.exe"
    assert "github.com" not in manifest.release_notes
    assert "@dbnz1978-netizen" not in manifest.release_notes
    assert manifest.release_url == ""


def test_unsigned_manifest_does_not_require_signature_or_embedded_public_key():
    document = _manifest_document()
    assert "signature" not in document
    manifest = parse_manifest(document)
    assert manifest.version == "1.3.0"


def test_manifest_rejects_unsafe_package_file_paths():
    document = _manifest_document()
    document["packages"]["python"]["filename"] = "../escape.zip"
    with pytest.raises(ManifestError, match="имя файла"):
        parse_manifest(document)


def test_startup_update_launcher_uses_manifest_version_field(monkeypatch, tmp_path):
    from app import main as main_module

    manifest = parse_manifest(_manifest_document())
    launches = []
    monkeypatch.setattr(main_module, "APP_ROOT", tmp_path)
    monkeypatch.setattr(main_module.sys, "frozen", True, raising=False)
    monkeypatch.setattr(
        main_module.subprocess,
        "Popen",
        lambda command, **kwargs: launches.append((command, kwargs)),
    )

    payload = {
        "helper_path": tmp_path / "CloudAgentUpdater.exe",
        "package_path": tmp_path / "CloudAgent_Windows_x64.zip",
        "package_asset": manifest.packages["windows-x64"],
        "manifest": manifest,
    }
    main_module._launch_startup_update(payload, app_pid=4321)

    assert len(launches) == 1
    command, options = launches[0]
    version_index = command.index("--version") + 1
    assert command[version_index] == manifest.version
    assert command[command.index("--parent-pid") + 1] == "4321"
    assert options["cwd"] == str(tmp_path)


def test_update_client_check_works_with_only_a_saved_repository_token():
    client = UpdateClient(token="github_pat_test_read_only")
    client.fetch_manifest_document = Mock(return_value=_manifest_document())
    try:
        result = client.check("1.2.0")
        assert result.update_available is True
        assert result.update_required is True
        assert result.latest_version == "1.3.0"
        client._require_ready()
    finally:
        client.close()



def test_update_manifest_can_allow_an_older_installed_version():
    document = _manifest_document()
    document["minimum_version"] = "1.2.0"
    manifest = parse_manifest(document)
    assert manifest.minimum_version == "1.2.0"

    client = UpdateClient(token="github_pat_test_read_only")
    client.fetch_manifest_document = Mock(return_value=document)
    try:
        result = client.check("1.2.5")
        assert result.update_available is True
        assert result.update_required is False
    finally:
        client.close()


def test_update_manifest_rejects_minimum_version_newer_than_release():
    document = _manifest_document()
    document["minimum_version"] = "1.4.0"
    with pytest.raises(ManifestError, match="не может быть новее"):
        parse_manifest(document)


def test_version_comparison_uses_numeric_semver():
    assert is_newer_version("1.10.0", "1.9.9")
    assert is_newer_version("2.0.0", "1.99.99")
    assert not is_newer_version("1.2.0", "1.2.0")
    assert not is_newer_version("1.1.9", "1.2.0")


def _fake_missing_pid() -> int:
    # A PID far outside the usual range; it is not this test process.
    return 2_000_000_000


def test_installer_preserves_user_data_and_backs_up_replaced_files(tmp_path: Path):
    root = tmp_path / "CloudAgent"
    (root / "app").mkdir(parents=True)
    (root / "sandbox" / "python").mkdir(parents=True)
    (root / "sandbox" / "node").mkdir(parents=True)
    (root / "sandbox" / "git" / "cmd").mkdir(parents=True)
    (root / "sandbox" / "npm-cache").mkdir(parents=True)
    (root / "sandbox" / "npm-global").mkdir(parents=True)
    (root / "sandbox" / "git-home").mkdir(parents=True)
    (root / "bootstrap" / "package").mkdir(parents=True)
    (root / "app" / "main.py").write_text("old app", encoding="utf-8")
    (root / "config.json").write_text('{"user":"keep"}', encoding="utf-8")
    (root / "sandbox" / "sbx_config.json").write_text('{"hosting_key":"keep"}', encoding="utf-8")
    (root / "cloud_agent_stats.json").write_text('{"accepted":7}', encoding="utf-8")
    (root / "sandbox" / "python" / "python.exe").write_bytes(b"local runtime")
    (root / "sandbox" / "node" / "node.exe").write_bytes(b"local node")
    (root / "sandbox" / "git" / "cmd" / "git.exe").write_bytes(b"local git")
    (root / "sandbox" / "npm-cache" / "marker").write_text("local npm cache", encoding="utf-8")
    (root / "sandbox" / "npm-global" / "npm.cmd").write_text("@echo off", encoding="utf-8")
    (root / "sandbox" / "git-home" / ".gitconfig").write_text("[user]\n\tname = Local\n", encoding="utf-8")
    local_prompt = root / "bootstrap" / "package" / "custom_instructions.md"
    local_prompt.write_text("local user instructions", encoding="utf-8")
    local_instruction = root / "bootstrap" / "package" / "CHATGPT_INSTRUCTIONS" / "START_HERE.md"
    local_instruction.parent.mkdir(parents=True)
    local_instruction.write_text("previous official instructions", encoding="utf-8")

    archive = tmp_path / "update.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("CloudAgent_Portable/app/main.py", "new app")
        bundle.writestr("CloudAgent_Portable/config.json", '{"malicious":"replace"}')
        bundle.writestr("CloudAgent_Portable/sandbox/sbx_config.json", '{"replace":true}')
        bundle.writestr("CloudAgent_Portable/cloud_agent_stats.json", '{"accepted":0}')
        bundle.writestr("CloudAgent_Portable/sandbox/python/python.exe", b"new runtime")
        bundle.writestr("CloudAgent_Portable/sandbox/node/node.exe", b"new node")
        bundle.writestr("CloudAgent_Portable/sandbox/git/cmd/git.exe", b"new git")
        bundle.writestr("CloudAgent_Portable/sandbox/npm-cache/marker", "replace cache")
        bundle.writestr("CloudAgent_Portable/sandbox/npm-global/npm.cmd", "replace global npm")
        bundle.writestr("CloudAgent_Portable/sandbox/git-home/.gitconfig", "[user]\n\tname = Replace\n")
        bundle.writestr("CloudAgent_Portable/bootstrap/package/custom_instructions.md", "release defaults must not overwrite local copy")
        bundle.writestr("CloudAgent_Portable/bootstrap/package/CHATGPT_INSTRUCTIONS/manifest.json", '{"instruction_version":"1.2.2"}')
        bundle.writestr("CloudAgent_Portable/bootstrap/package/CHATGPT_INSTRUCTIONS/START_HERE.md", "new official instructions")
        bundle.writestr("CloudAgent_Portable/CloudAgent.exe", b"fake test executable")
        bundle.writestr("CloudAgent_Portable/VERSION", "1.3.0\n")
        bundle.writestr("CloudAgent_Portable/_internal/app/sandbox/shared_service.py", b"service code")
        bundle.writestr("CloudAgent_Portable/_internal/sandbox/handler.py", b"handler code")
        bundle.writestr("CloudAgent_Portable/_internal/sandbox/shared_client.py", b"client")
        bundle.writestr("CloudAgent_Portable/_internal/sandbox/sbx.py", b"sbx")
        bundle.writestr("CloudAgent_Portable/_internal/sandbox/sbx_ipc.py", b"ipc")
        bundle.writestr("CloudAgent_Portable/_internal/sandbox/appcontainer_runner.py", b"runner")
        bundle.writestr("CloudAgent_Portable/_internal/sandbox/appcontainer_broker.py", b"broker")
        bundle.writestr("CloudAgent_Portable/_internal/sandbox/network_gateway.py", b"gateway")

    import hashlib
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    backup = apply_update(
        archive_path=archive,
        target_root=root,
        expected_sha256=digest,
        version="1.3.0",
        parent_pid=_fake_missing_pid(),
        restart_mode="exe",
        restart=False,
    )
    assert (root / "app" / "main.py").read_text(encoding="utf-8") == "new app"
    assert (root / "config.json").read_text(encoding="utf-8") == '{"user":"keep"}'
    assert (root / "sandbox" / "sbx_config.json").read_text(encoding="utf-8") == '{"hosting_key":"keep"}'
    assert (root / "cloud_agent_stats.json").read_text(encoding="utf-8") == '{"accepted":7}'
    assert (root / "sandbox" / "python" / "python.exe").read_bytes() == b"local runtime"
    assert (root / "sandbox" / "node" / "node.exe").read_bytes() == b"local node"
    assert (root / "sandbox" / "git" / "cmd" / "git.exe").read_bytes() == b"local git"
    assert (root / "sandbox" / "npm-cache" / "marker").read_text(encoding="utf-8") == "local npm cache"
    assert (root / "sandbox" / "npm-global" / "npm.cmd").read_text(encoding="utf-8") == "@echo off"
    assert (root / "sandbox" / "git-home" / ".gitconfig").read_text(encoding="utf-8") == "[user]\n\tname = Local\n"
    assert local_prompt.read_text(encoding="utf-8") == "local user instructions"
    assert local_instruction.read_text(encoding="utf-8") == "new official instructions"
    assert (backup / "bootstrap" / "package" / "CHATGPT_INSTRUCTIONS" / "START_HERE.md").read_text(encoding="utf-8") == "previous official instructions"
    assert (backup / "app" / "main.py").read_text(encoding="utf-8") == "old app"
    backup_manifest = json.loads((backup / "backup_manifest.json").read_text(encoding="utf-8"))
    assert any(entry["path"] == "bootstrap/package/CHATGPT_INSTRUCTIONS/START_HERE.md" for entry in backup_manifest["files"])
    assert all(entry["path"] != "bootstrap/package/custom_instructions.md" for entry in backup_manifest["files"])
    receipt = json.loads((root / "updates" / "installed_version.json").read_text(encoding="utf-8"))
    assert receipt["version"] == "1.3.0"
    assert receipt["integrity_schema"] == "cloud-agent-installed-files/v1"
    assert any(item["path"] == "app/main.py" for item in receipt["files"])
    from app.updater.integrity import verify_installed_integrity
    assert verify_installed_integrity(root)["status"] == "ok"
    (root / "app" / "main.py").write_text("corrupted", encoding="utf-8")
    report = verify_installed_integrity(root)
    assert report["status"] == "mismatch"
    assert any("SHA-256" in item for item in report["problems"])



def test_installer_rejects_incomplete_portable_package_before_replacing_files(tmp_path: Path):
    root = tmp_path / "CloudAgent"
    (root / "_internal" / "app" / "sandbox").mkdir(parents=True)
    (root / "CloudAgent.exe").write_bytes(b"previous executable")
    (root / "VERSION").write_text("1.3.1\n", encoding="utf-8")
    previous_service = root / "_internal" / "app" / "sandbox" / "shared_service.py"
    previous_service.write_bytes(b"previous service")

    archive = tmp_path / "incomplete-update.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("CloudAgent_Portable/CloudAgent.exe", b"new executable")
        bundle.writestr("CloudAgent_Portable/VERSION", "1.3.2\n")
        bundle.writestr("CloudAgent_Portable/_internal/sandbox/handler.py", b"handler")

    import hashlib
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    with pytest.raises(InstallerError, match=r"_internal/app/sandbox/shared_service\.py"):
        apply_update(
            archive_path=archive,
            target_root=root,
            expected_sha256=digest,
            version="1.3.2",
            parent_pid=_fake_missing_pid(),
            restart_mode="exe",
            restart=False,
        )

    assert (root / "CloudAgent.exe").read_bytes() == b"previous executable"
    assert (root / "VERSION").read_text(encoding="utf-8") == "1.3.1\n"
    assert previous_service.read_bytes() == b"previous service"
    assert not (root / "updates" / "installed_version.json").exists()


def test_installer_rejects_package_version_mismatch_before_replacing_files(tmp_path: Path):
    root = tmp_path / "CloudAgent"
    root.mkdir()
    archive = tmp_path / "wrong-version.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("CloudAgent_Portable/CloudAgent.exe", b"new executable")
        bundle.writestr("CloudAgent_Portable/VERSION", "1.3.1\n")
        bundle.writestr("CloudAgent_Portable/_internal/app/sandbox/shared_service.py", b"service")
        bundle.writestr("CloudAgent_Portable/_internal/sandbox/handler.py", b"handler")
        bundle.writestr("CloudAgent_Portable/_internal/sandbox/shared_client.py", b"client")
        bundle.writestr("CloudAgent_Portable/_internal/sandbox/sbx.py", b"sbx")
        bundle.writestr("CloudAgent_Portable/_internal/sandbox/sbx_ipc.py", b"ipc")
        bundle.writestr("CloudAgent_Portable/_internal/sandbox/appcontainer_runner.py", b"runner")
        bundle.writestr("CloudAgent_Portable/_internal/sandbox/appcontainer_broker.py", b"broker")
        bundle.writestr("CloudAgent_Portable/_internal/sandbox/network_gateway.py", b"gateway")

    import hashlib
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    with pytest.raises(InstallerError, match="не совпадает"):
        apply_update(
            archive_path=archive,
            target_root=root,
            expected_sha256=digest,
            version="1.3.2",
            parent_pid=_fake_missing_pid(),
            restart_mode="exe",
            restart=False,
        )

    assert not (root / "CloudAgent.exe").exists()
    assert not (root / "VERSION").exists()
    assert not (root / "updates" / "installed_version.json").exists()

def test_installer_rejects_path_traversal_without_modifying_target(tmp_path: Path):
    root = tmp_path / "CloudAgent"
    root.mkdir()
    marker = root / "existing.txt"
    marker.write_text("untouched", encoding="utf-8")
    archive = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("../outside.txt", "escape")
    import hashlib
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    with pytest.raises(InstallerError, match="путь"):
        apply_update(
            archive_path=archive,
            target_root=root,
            expected_sha256=digest,
            version="1.3.0",
            parent_pid=_fake_missing_pid(),
            restart_mode="exe",
            restart=False,
        )
    assert marker.read_text(encoding="utf-8") == "untouched"
    assert not (tmp_path / "outside.txt").exists()


def test_installer_rejects_windows_reserved_device_paths(tmp_path: Path):
    root = tmp_path / "CloudAgent"
    root.mkdir()
    archive = tmp_path / "bad-device.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("CloudAgent_Portable/CON.txt", "not allowed")
    import hashlib
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    with pytest.raises(InstallerError, match="Зарезервированное"):
        apply_update(
            archive_path=archive,
            target_root=root,
            expected_sha256=digest,
            version="1.3.0",
            parent_pid=_fake_missing_pid(),
            restart_mode="exe",
            restart=False,
        )


def test_installer_rejects_archive_hash_mismatch(tmp_path: Path):
    root = tmp_path / "CloudAgent"
    root.mkdir()
    archive = tmp_path / "update.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("app/main.py", "code")
    with pytest.raises(InstallerError, match="SHA-256"):
        apply_update(
            archive_path=archive,
            target_root=root,
            expected_sha256="0" * 64,
            version="1.3.0",
            parent_pid=_fake_missing_pid(),
            restart_mode="python",
            restart=False,
        )


def test_update_client_validates_contents_read_access_for_private_repository():
    client = UpdateClient(token="github_pat_test_read_only")
    response = Mock()
    response.status_code = 200
    client.session.get = Mock(return_value=response)
    try:
        client.validate_access()
        args, kwargs = client.session.get.call_args
        assert args[0].endswith("/repos/dbnz1978-netizen/cloud-agent-app/contents/updater/update_manifest.json")
        assert kwargs["params"] == {"ref": "main"}
        assert kwargs["timeout"] == client.timeout
        assert client.session.headers["Authorization"] == "Bearer github_pat_test_read_only"
        response.close.assert_called_once()
    finally:
        client.close()


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [(401, "не принят"), (403, "отказал в чтении"), (404, "(?i)не найден файл")],
)
def test_update_client_explains_private_repository_token_failures(status_code, expected):
    client = UpdateClient(token="github_pat_test_read_only")
    response = Mock()
    response.status_code = status_code
    client.session.get = Mock(return_value=response)
    try:
        with pytest.raises(UpdateError, match=expected):
            client.validate_access()
        response.close.assert_called_once()
    finally:
        client.close()


def test_python_runtime_requirements_use_existing_venv_interpreter(tmp_path: Path, monkeypatch):
    python_exe = tmp_path / ".venv" / "Scripts" / "python.exe"
    python_exe.parent.mkdir(parents=True)
    python_exe.write_bytes(b"test interpreter marker")
    requirements = tmp_path / "requirements-runtime.txt"
    requirements.write_text("cryptography>=44,<47\n", encoding="utf-8")

    calls = []
    class Completed:
        returncode = 0
        stdout = "installed"
        stderr = ""

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return Completed()

    monkeypatch.setattr(installer.subprocess, "run", fake_run)
    installer._install_python_runtime_requirements(tmp_path, str(python_exe))

    assert calls
    command, kwargs = calls[0]
    assert command[:4] == [str(python_exe), "-m", "pip", "install"]
    assert command[-2:] == ["-r", str(requirements)]
    assert kwargs["cwd"] == str(tmp_path)
    assert kwargs["timeout"] == 900


def test_installer_restarts_previous_version_when_update_archive_is_rejected(tmp_path: Path, monkeypatch):
    root = tmp_path / "CloudAgent"
    root.mkdir()
    (root / "app").mkdir()
    (root / "app" / "main.py").write_text("old version", encoding="utf-8")
    archive = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("../escape.txt", "blocked")
    import hashlib
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()

    started = []
    class FakeProcess:
        def poll(self):
            return None

    monkeypatch.setattr(installer, "_restart", lambda target, mode, python: (started.append((target, mode, python)) or FakeProcess()))
    monkeypatch.setattr(installer.time, "sleep", lambda _seconds: None)

    with pytest.raises(InstallerError, match="Предыдущая версия восстановлена и запущена"):
        apply_update(
            archive_path=archive,
            target_root=root,
            expected_sha256=digest,
            version="1.3.0",
            parent_pid=_fake_missing_pid(),
            restart_mode="python",
            python_executable="C:/fake/python.exe",
            restart=True,
        )

    assert len(started) == 1
    assert started[0][0] == root
    assert started[0][1] == "python"
    assert (root / "app" / "main.py").read_text(encoding="utf-8") == "old version"
    assert not (tmp_path / "escape.txt").exists()


def test_updater_cli_self_test_is_side_effect_free(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert updater_cli_main(["--self-test"]) == 0
    assert list(tmp_path.iterdir()) == []


def test_update_client_reports_actual_downloaded_bytes(tmp_path: Path):
    import hashlib

    client = UpdateClient(token="github_pat_test_read_only")
    response = Mock()
    response.status_code = 200
    response.iter_content.return_value = [b"abc", b"def"]
    client.session.get = Mock(return_value=response)
    progress = []
    try:
        target = client.download_asset(
            asset_id=123,
            filename="update.zip",
            expected_size=6,
            expected_sha256=hashlib.sha256(b"abcdef").hexdigest(),
            destination_dir=tmp_path,
            progress=lambda current, total: progress.append((current, total)),
        )
        assert target.read_bytes() == b"abcdef"
        assert progress == [(0, 6), (3, 6), (6, 6)]
    finally:
        client.close()
