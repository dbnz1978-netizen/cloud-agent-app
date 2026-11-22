from __future__ import annotations

from pathlib import Path

import app.core.paths as paths
from app.core.config import DEFAULT_CONFIG, ConfigStore
from app.sandbox.controller import resolve_sandbox_path


def test_frozen_application_root_is_folder_containing_exe(tmp_path: Path, monkeypatch):
    app_dir = tmp_path / "USB" / "CloudAgent"
    app_dir.mkdir(parents=True)
    executable = app_dir / "CloudAgent.exe"
    executable.touch()
    monkeypatch.setattr(paths.sys, "frozen", True, raising=False)
    monkeypatch.setattr(paths.sys, "executable", str(executable))

    assert paths.application_root() == app_dir.resolve()


def test_source_application_root_is_project_root(tmp_path: Path, monkeypatch):
    project = tmp_path / "USB" / "CloudAgent"
    fake_module = project / "app" / "core" / "paths.py"
    fake_module.parent.mkdir(parents=True)
    fake_module.touch()
    monkeypatch.setattr(paths.sys, "frozen", False, raising=False)
    monkeypatch.setattr(paths, "__file__", str(fake_module))

    assert paths.application_root() == project.resolve()


def test_default_persistent_paths_are_project_relative():
    root = paths.APP_ROOT.resolve()
    for path in (paths.SANDBOX_ROOT, paths.CONFIG_PATH, paths.LOG_PATH,
                 paths.CONTROL_PATH, paths.JOBS_ROOT):
        assert path.resolve() == root or root in path.resolve().parents


def test_sandbox_path_tracks_project_when_folder_is_moved(tmp_path: Path):
    portable_root = tmp_path / "E-drive" / "CloudAgent"
    portable_root.mkdir(parents=True)
    config = ConfigStore(portable_root / "config.json")
    config.save({"sandbox": {"path": "Z:/old/CloudAgent/sandbox", "path_mode": "project"}})

    resolved = resolve_sandbox_path(config, app_root=portable_root)
    assert resolved == portable_root / "sandbox"


def test_new_config_uses_project_managed_sandbox_path():
    assert DEFAULT_CONFIG["sandbox"]["path_mode"] == "project"



def test_portable_vault_and_user_data_paths_are_inside_application_root():
    for path in (
        paths.DATA_ROOT, paths.VAULT_ROOT, paths.VAULT_PATH,
        paths.AGENT_CONFIG_ROOT, paths.FILES_ROOT, paths.BACKUPS_ROOT, paths.CACHE_ROOT,
    ):
        resolved = path.resolve()
        assert resolved == paths.APP_ROOT.resolve() or paths.APP_ROOT.resolve() in resolved.parents
    assert paths.VAULT_PATH.name == "secrets.vault"
