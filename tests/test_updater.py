from __future__ import annotations

import base64
import json
import os
import runpy
import stat
import zipfile
from pathlib import Path

import pytest
from unittest.mock import Mock
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.updater import installer
from app.updater.cli import main as updater_cli_main
from app.updater.client import UpdateClient, UpdateError

from app.updater.installer import InstallerError, apply_update
from app.updater.manifest import (
    ManifestError,
    canonical_manifest_payload,
    is_newer_version,
    parse_signed_manifest,
)


def _signed_manifest():
    private_key = Ed25519PrivateKey.generate()
    public_bytes = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    public_b64 = base64.b64encode(public_bytes).decode("ascii")
    document = {
        "schema": "cloud-agent-update-manifest/v1",
        "product": "CloudAgent",
        "channel": "stable",
        "latest_version": "1.3.0",
        "minimum_updater_version": "1.0.0",
        "published_at": "2026-11-20T00:00:00Z",
        "release_notes": "Исправления и улучшения.",
        "release_url": "https://github.com/dbnz1978-netizen/cloud-agent-app/releases/tag/v1.3.0",
        "packages": {
            "python": {"asset_id": 101, "filename": "CloudAgent_Python_Source_v1.3.0.zip", "size_bytes": 100, "sha256": "a" * 64},
            "windows-x64": {"asset_id": 102, "filename": "CloudAgent_Windows_x64_v1.3.0.zip", "size_bytes": 200, "sha256": "b" * 64},
            "updater": {"asset_id": 103, "filename": "CloudAgentUpdater.exe", "size_bytes": 300, "sha256": "c" * 64},
        },
    }
    signature = private_key.sign(canonical_manifest_payload(document))
    document["signature"] = {
        "algorithm": "Ed25519",
        "key_id": "test-key",
        "value": base64.b64encode(signature).decode("ascii"),
    }
    return document, public_b64


def test_signed_manifest_accepts_valid_ed25519_signature():
    document, public_b64 = _signed_manifest()
    manifest = parse_signed_manifest(document, public_b64)
    assert manifest.version == "1.3.0"
    assert manifest.packages["python"].asset_id == 101
    assert manifest.packages["updater"].filename == "CloudAgentUpdater.exe"


def test_signed_manifest_rejects_modified_document():
    document, public_b64 = _signed_manifest()
    document["release_notes"] = "Подменённый текст."
    with pytest.raises(ManifestError, match="Подпись"):
        parse_signed_manifest(document, public_b64)


def test_signed_manifest_requires_pinned_public_key():
    document, _ = _signed_manifest()
    with pytest.raises(ManifestError, match="не закреплён"):
        parse_signed_manifest(document, "")


def test_signed_manifest_rejects_external_urls_as_package_locations():
    document, public_b64 = _signed_manifest()
    document["packages"]["python"]["filename"] = "../escape.zip"
    private_key = Ed25519PrivateKey.generate()
    public_bytes = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    document["signature"]["value"] = base64.b64encode(
        private_key.sign(canonical_manifest_payload(document))
    ).decode("ascii")
    with pytest.raises(ManifestError, match="имя файла"):
        parse_signed_manifest(document, base64.b64encode(public_bytes).decode("ascii"))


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
    (root / "bootstrap" / "package").mkdir(parents=True)
    (root / "app" / "main.py").write_text("old app", encoding="utf-8")
    (root / "config.json").write_text('{"user":"keep"}', encoding="utf-8")
    (root / "sandbox" / "sbx_config.json").write_text('{"hosting_key":"keep"}', encoding="utf-8")
    (root / "cloud_agent_stats.json").write_text('{"accepted":7}', encoding="utf-8")
    (root / "sandbox" / "python" / "python.exe").write_bytes(b"local runtime")
    local_prompt = root / "bootstrap" / "package" / "custom_instructions.md"
    local_prompt.write_text("local user instructions", encoding="utf-8")

    archive = tmp_path / "update.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("CloudAgent_Portable/app/main.py", "new app")
        bundle.writestr("CloudAgent_Portable/config.json", '{"malicious":"replace"}')
        bundle.writestr("CloudAgent_Portable/sandbox/sbx_config.json", '{"replace":true}')
        bundle.writestr("CloudAgent_Portable/cloud_agent_stats.json", '{"accepted":0}')
        bundle.writestr("CloudAgent_Portable/sandbox/python/python.exe", b"new runtime")
        bundle.writestr("CloudAgent_Portable/bootstrap/package/custom_instructions.md", "release defaults must not overwrite local copy")
        bundle.writestr("CloudAgent_Portable/CloudAgent.exe", b"fake test executable")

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
    assert local_prompt.read_text(encoding="utf-8") == "local user instructions"
    assert (backup / "app" / "main.py").read_text(encoding="utf-8") == "old app"
    backup_manifest = json.loads((backup / "backup_manifest.json").read_text(encoding="utf-8"))
    assert all(not entry["path"].startswith("bootstrap/package/") for entry in backup_manifest["files"])
    receipt = json.loads((root / "updates" / "installed_version.json").read_text(encoding="utf-8"))
    assert receipt["version"] == "1.3.0"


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


def test_inject_release_settings_embeds_public_key_but_never_the_readonly_token(tmp_path: Path, monkeypatch):
    private_key = Ed25519PrivateKey.generate()
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    public_bytes = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    public_b64 = base64.b64encode(public_bytes).decode("ascii")
    token = "github_pat_READONLY_TEST_TOKEN_VALUE"

    (tmp_path / "app" / "updater").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CLOUD_AGENT_UPDATE_READONLY_TOKEN", token)
    monkeypatch.setenv("CLOUD_AGENT_UPDATE_PUBLIC_KEY_B64", public_b64)
    monkeypatch.setenv("CLOUD_AGENT_UPDATE_SIGNING_PRIVATE_KEY_PEM", private_pem)

    script = Path(__file__).resolve().parents[1] / "scripts" / "inject_update_settings.py"
    namespace = runpy.run_path(str(script), run_name="updater_secret_injection_test")
    assert namespace["main"]() == 0

    embedded = (tmp_path / "app" / "updater" / "embedded.py").read_text(encoding="utf-8")
    assert token not in embedded
    assert "UPDATE_ACCESS_TOKEN" not in embedded
    assert public_b64 in embedded
    assert private_pem not in embedded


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
    [(401, "не принял"), (403, "отказал в чтении"), (404, "не открыл файл")],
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
