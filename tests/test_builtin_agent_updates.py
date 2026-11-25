from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from app.core import agent_workspace


def _configure_bundle(tmp_path: Path, monkeypatch, source: bytes, previous: tuple[str, ...] = ()):
    bundle_root = tmp_path / "bundle"
    source_path = bundle_root / "crazyrouter-image" / "agent.py"
    source_path.parent.mkdir(parents=True)
    source_path.write_bytes(source)
    specification = {
        "sha256": hashlib.sha256(source).hexdigest(),
        "previous_sha256s": previous,
    }
    monkeypatch.setattr(agent_workspace, "_BUNDLED_AGENT_ROOT", bundle_root)
    monkeypatch.setitem(agent_workspace._BUILTIN_AGENT_MODULES, "crazyrouter-image", specification)
    return source_path


def test_builtin_agent_is_installed_for_a_new_or_saved_profile(tmp_path: Path, monkeypatch):
    source = b"def run(context):\n    return {'status': 'ready'}\n"
    _configure_bundle(tmp_path, monkeypatch, source)

    folder = agent_workspace.ensure_agent_workspace("crazyrouter-image", root=tmp_path / "agents")

    assert (folder / "agent.py").read_bytes() == source
    assert agent_workspace.install_builtin_agent_modules(
        ["crazyrouter-image"], root=tmp_path / "agents"
    )[0]["status"] == "up_to_date"


def test_builtin_agent_migrates_only_a_known_stock_hash_and_keeps_backup(tmp_path: Path, monkeypatch):
    old_source = b"def run(context):\n    return {'status': 'old-stock'}\n"
    new_source = b"def run(context):\n    return {'status': 'updated-stock'}\n"
    old_hash = hashlib.sha256(old_source).hexdigest()
    _configure_bundle(tmp_path, monkeypatch, new_source, (old_hash,))

    target = tmp_path / "agents" / "crazyrouter-image" / "agent.py"
    target.parent.mkdir(parents=True)
    target.write_bytes(old_source)

    result = agent_workspace.install_builtin_agent_modules(
        ["crazyrouter-image"], root=tmp_path / "agents"
    )[0]

    assert result["status"] == "updated"
    assert target.read_bytes() == new_source
    backup = Path(result["backup_path"])
    assert backup.read_bytes() == old_source
    assert hashlib.sha256(backup.read_bytes()).hexdigest() == old_hash


def test_builtin_agent_never_overwrites_unknown_or_custom_code(tmp_path: Path, monkeypatch):
    custom_source = b"def run(context):\n    return {'status': 'my-custom-code'}\n"
    bundled_source = b"def run(context):\n    return {'status': 'official'}\n"
    _configure_bundle(tmp_path, monkeypatch, bundled_source)

    target = tmp_path / "agents" / "crazyrouter-image" / "agent.py"
    target.parent.mkdir(parents=True)
    target.write_bytes(custom_source)

    result = agent_workspace.install_builtin_agent_modules(
        ["crazyrouter-image"], root=tmp_path / "agents"
    )[0]

    assert result["status"] == "custom_preserved"
    assert target.read_bytes() == custom_source


def test_builtin_agent_rejects_corrupted_bundled_resource_before_install(tmp_path: Path, monkeypatch):
    source_path = _configure_bundle(
        tmp_path, monkeypatch, b"def run(context):\n    return {'status': 'official'}\n"
    )
    specification = dict(agent_workspace._BUILTIN_AGENT_MODULES["crazyrouter-image"])
    specification["sha256"] = "0" * 64
    monkeypatch.setitem(agent_workspace._BUILTIN_AGENT_MODULES, "crazyrouter-image", specification)

    with pytest.raises(ValueError, match="Контрольная сумма"):
        agent_workspace.ensure_agent_workspace("crazyrouter-image", root=tmp_path / "agents")

    assert not (tmp_path / "agents" / "crazyrouter-image" / "agent.py").exists()
    assert source_path.is_file()


def test_other_agent_workspaces_keep_the_existing_template_behavior(tmp_path: Path, monkeypatch):
    _configure_bundle(
        tmp_path, monkeypatch, b"def run(context):\n    return {'status': 'official'}\n"
    )

    folder = agent_workspace.ensure_agent_workspace("custom-agent", root=tmp_path / "agents")

    assert "NotImplementedError" in (folder / "agent.py").read_text(encoding="utf-8")
    assert not (tmp_path / "agents" / "custom-agent" / "agent.py").read_bytes().startswith(b"def run")


def test_released_bundle_contains_the_pinned_agent_module_and_hash(tmp_path: Path):
    repository_root = Path(__file__).resolve().parents[1]
    module_path = repository_root / "app" / "bundled_agents" / "crazyrouter-image" / "agent.py"
    expected_hash = "89620d9188861ed83073eb2d035495a59c205d6263f309b621df2400c6d637cd"

    assert hashlib.sha256(module_path.read_bytes()).hexdigest() == expected_hash
    spec = (repository_root / "CloudAgent.spec").read_text(encoding="utf-8")
    workflow = (repository_root / ".github" / "workflows" / "release-windows-draft.yml").read_text(encoding="utf-8")
    assert "app/bundled_agents/crazyrouter-image/agent.py" in spec
    assert "_internal/app/bundled_agents/crazyrouter-image/agent.py" in workflow
    assert expected_hash in workflow


def test_existing_verified_local_line_ending_variant_is_recognized_as_current(tmp_path: Path, monkeypatch):
    bundled_source = b"def run(context):\n    return {'status': 'same-code'}\n"
    local_line_ending_variant = b"def run(context):\r\n    return {'status': 'same-code'}\r\n"
    source_hash = hashlib.sha256(bundled_source).hexdigest()
    local_hash = hashlib.sha256(local_line_ending_variant).hexdigest()
    _configure_bundle(tmp_path, monkeypatch, bundled_source)
    specification = dict(agent_workspace._BUILTIN_AGENT_MODULES["crazyrouter-image"])
    specification["equivalent_sha256s"] = (local_hash,)
    monkeypatch.setitem(agent_workspace._BUILTIN_AGENT_MODULES, "crazyrouter-image", specification)

    target = tmp_path / "agents" / "crazyrouter-image" / "agent.py"
    target.parent.mkdir(parents=True)
    target.write_bytes(local_line_ending_variant)

    result = agent_workspace.install_builtin_agent_modules(
        ["crazyrouter-image"], root=tmp_path / "agents"
    )[0]

    assert source_hash == specification["sha256"]
    assert result["status"] == "up_to_date"
    assert target.read_bytes() == local_line_ending_variant
