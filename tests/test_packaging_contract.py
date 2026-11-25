from pathlib import Path

import pytest

from app.sandbox import controller
from app.updater.installer import _normalize_archive_path


def test_shared_service_is_included_as_a_file_beside_the_controller_module():
    root = Path(__file__).resolve().parents[1]
    shared_service = root / "app" / "sandbox" / "shared_service.py"
    spec = (root / "CloudAgent.spec").read_text(encoding="utf-8")

    assert shared_service.is_file()
    assert '("app/sandbox/shared_service.py", "app/sandbox")' in spec


def test_service_script_falls_back_to_pyinstaller_bundle_root(tmp_path, monkeypatch):
    bundle_root = tmp_path / "_internal"
    bundled_service = bundle_root / "app" / "sandbox" / "shared_service.py"
    bundled_service.parent.mkdir(parents=True)
    bundled_service.write_text("print('shared service')\\n", encoding="utf-8")

    # Simulate a PyInstaller module path that is not a physical file in _internal.
    monkeypatch.setattr(controller, "__file__", str(tmp_path / "pyz" / "controller.py"))
    monkeypatch.setattr(controller.sys, "_MEIPASS", str(bundle_root), raising=False)

    sandbox_root = tmp_path / "sandbox"
    sandbox_root.mkdir()
    instance = object.__new__(controller.SandboxController)
    instance.root = sandbox_root

    installed = instance._service_script()
    assert installed == sandbox_root / ".deepseekchat_shared_service.py"
    assert installed.read_text(encoding="utf-8") == "print('shared service')\\n"


def test_service_script_reports_searched_paths_when_bundle_resource_is_missing(tmp_path, monkeypatch):
    bundle_root = tmp_path / "_internal"
    monkeypatch.setattr(controller, "__file__", str(tmp_path / "pyz" / "controller.py"))
    monkeypatch.setattr(controller.sys, "_MEIPASS", str(bundle_root), raising=False)
    monkeypatch.setattr(controller, "APP_ROOT", tmp_path / "empty-app-root")

    sandbox_root = tmp_path / "sandbox"
    sandbox_root.mkdir()
    instance = object.__new__(controller.SandboxController)
    instance.root = sandbox_root

    with pytest.raises(RuntimeError, match="Проверены пути"):
        instance._service_script()


def test_instruction_cache_is_preserved_during_app_updates():
    assert _normalize_archive_path("instructions_cache/state.json", "") is None
    assert _normalize_archive_path("instructions_cache/versions/v1.0.0/file.md", "") is None



def test_updater_never_replaces_user_vault_or_portable_user_data():
    assert _normalize_archive_path("data/vault/secrets.vault", "") is None
    assert _normalize_archive_path("data/config/agents.db", "") is None
    assert _normalize_archive_path("files/generated.png", "") is None
    assert _normalize_archive_path("backups/config-backup.json", "") is None
    assert _normalize_archive_path("cache/temporary.bin", "") is None



def test_source_package_script_excludes_portable_vault_and_user_data():
    root = Path(__file__).resolve().parents[1]
    script = (root / "scripts" / "build_source_package.py").read_text(encoding="utf-8")
    assert '"data/"' in script
    assert '"portable.mode"' in script
    assert '"files/"' in script

def test_workflow_artifact_storage_quota_cannot_block_ci_or_stable_release():
    root = Path(__file__).resolve().parents[1]
    ci = (root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    release = (root / ".github" / "workflows" / "release-windows-draft.yml").read_text(encoding="utf-8")

    assert "      - name: Upload portable test build\n        # This CI-only convenience artifact must not block validation when GitHub storage is full.\n        continue-on-error: true" in ci
    # Release assets are uploaded directly to GitHub Releases. Do not duplicate them
    # in Actions artifact storage, which may be at quota.
    assert "      - name: Upload build artifacts" not in release
    assert "CloudAgent_Python_Source_v${{ steps.meta.outputs.version }}.zip" in release
    assert "CloudAgent_Windows_x64_v${{ steps.meta.outputs.version }}.zip" in release
    assert "CloudAgentUpdater.exe" in release
    assert "manifest_only" in release


def test_manifest_only_release_installs_its_publisher_dependency():
    root = Path(__file__).resolve().parents[1]
    workflow = (root / ".github" / "workflows" / "release-windows-draft.yml").read_text(encoding="utf-8")

    assert "Install manifest publisher dependency" in workflow
    assert "steps.guard.outputs.manifest_only == 'true'" in workflow
    assert 'python -m pip install "requests>=2.32,<3"' in workflow


def test_server_components_are_bundled_in_portable_app_and_verified_by_manifest():
    root = Path(__file__).resolve().parents[1]
    spec = (root / "CloudAgent.spec").read_text(encoding="utf-8")
    validator = (root / "scripts" / "validate_server_component_bundle.py").read_text(encoding="utf-8")
    for relative in (
        "manifest.json",
        "handler/handler.php",
        "handler/handler_security.php",
        "updater/updater.php",
    ):
        assert relative in spec
    assert "server_components/dch_site_handler" in spec
    assert "compat/handler.php" in spec
    assert "legacy/dch-updater.php" in spec
    assert "EXPECTED_FILES" in validator
    assert "EXPECTED_MIGRATION_FILES" in validator
    assert "hashlib.sha256" in validator
