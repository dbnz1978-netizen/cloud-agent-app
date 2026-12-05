from __future__ import annotations

import hashlib
import os
import zipfile
from pathlib import Path
from importlib.util import module_from_spec, spec_from_file_location

import app.cloud_agent.runtime_manager as runtime_manager

_HANDLER_PATH = Path(__file__).resolve().parents[1] / "sandbox" / "handler.py"
_HANDLER_SPEC = spec_from_file_location("cloud_agent_sandbox_handler_tests", _HANDLER_PATH)
assert _HANDLER_SPEC is not None and _HANDLER_SPEC.loader is not None
handler = module_from_spec(_HANDLER_SPEC)
_HANDLER_SPEC.loader.exec_module(handler)


def _write_zip(path: Path, files: dict[str, bytes]) -> str:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_node_sha256_listing_requires_exact_filename_and_valid_digest():
    digest = "a" * 64
    listing = f"{digest}  node-v26.14.0-win-x64.zip\n{'b' * 64}  node-v26.14.0-win-arm64.zip\n"
    assert runtime_manager._sha256_from_listing(listing, "node-v26.14.0-win-x64.zip") == digest


def test_node_sha256_listing_rejects_missing_or_malformed_entry():
    try:
        runtime_manager._sha256_from_listing("bad-hash  node-v26.14.0-win-x64.zip", "node-v26.14.0-win-x64.zip")
    except RuntimeError as exc:
        assert "неверную сумму" in str(exc)
    else:
        raise AssertionError("Malformed SHA-256 value was accepted")
    try:
        runtime_manager._sha256_from_listing("a" * 64 + "  another.zip", "node-v26.14.0-win-x64.zip")
    except RuntimeError as exc:
        assert "нет файла" in str(exc)
    else:
        raise AssertionError("Missing archive entry was accepted")


def test_ensure_node_installs_only_verified_archive(monkeypatch, tmp_path: Path):
    root, temp = tmp_path / "sandbox", tmp_path / "temp"
    root.mkdir()
    temp.mkdir()
    archive = temp / "source-node.zip"
    digest = _write_zip(archive, {
        "node-v26.14.0-win-x64/node.exe": b"node-binary",
        "node-v26.14.0-win-x64/npm.cmd": b"npm-launcher",
        "node-v26.14.0-win-x64/node_modules/npm/bin/npm-cli.js": b"npm-cli",
    })
    monkeypatch.setattr(runtime_manager, "_fetch_node_archive_sha256", lambda: digest)
    def fake_download(url, destination, progress=None, label="Загрузка", max_bytes=None):
        Path(destination).write_bytes(archive.read_bytes())
    def fake_run_checked(command, *, cwd=None, env=None):
        if len(command) > 1 and str(command[1]).endswith("npm-cli.js"):
            return "11.21.3"
        return "v26.14.0"
    monkeypatch.setattr(runtime_manager, "_download", fake_download)
    monkeypatch.setattr(runtime_manager, "_run_checked", fake_run_checked)
    runtime_manager._ensure_node(root, temp, None)
    assert (root / "node" / "node.exe").read_bytes() == b"node-binary"
    assert (root / "node" / "npm.cmd").is_file()
    assert (root / "node" / "npmrc").is_file()
    assert (root / "node" / "npm-global.npmrc").is_file()
    assert (root / "npm-global").is_dir()


def test_ensure_node_rejects_bad_hash_without_replacing_previous_install(monkeypatch, tmp_path: Path):
    root, temp = tmp_path / "sandbox", tmp_path / "temp"
    node = root / "node"
    node.mkdir(parents=True)
    temp.mkdir()
    (node / "node.exe").write_bytes(b"old-node")
    archive = temp / "source-node.zip"
    _write_zip(archive, {
        "node-v26.14.0-win-x64/node.exe": b"new-node",
        "node-v26.14.0-win-x64/npm.cmd": b"npm",
        "node-v26.14.0-win-x64/node_modules/npm/bin/npm-cli.js": b"cli",
    })
    monkeypatch.setattr(runtime_manager, "_fetch_node_archive_sha256", lambda: "0" * 64)
    def fake_download(url, destination, progress=None, label="Загрузка", max_bytes=None):
        Path(destination).write_bytes(archive.read_bytes())
    monkeypatch.setattr(runtime_manager, "_download", fake_download)
    try:
        runtime_manager._ensure_node(root, temp, None)
    except RuntimeError as exc:
        assert "SHA-256" in str(exc)
    else:
        raise AssertionError("Archive with an invalid checksum was accepted")
    assert (node / "node.exe").read_bytes() == b"old-node"


def test_ensure_git_installs_verified_mingit(monkeypatch, tmp_path: Path):
    root, temp = tmp_path / "sandbox", tmp_path / "temp"
    root.mkdir()
    temp.mkdir()
    archive = temp / "source-git.zip"
    digest = _write_zip(archive, {
        "cmd/git.exe": b"git-exe",
        "mingw64/bin/msys-2.0.dll": b"runtime",
        "usr/bin/bash.exe": b"bash",
    })
    monkeypatch.setattr(runtime_manager, "GIT_ARCHIVE_SHA256", digest)
    def fake_download(url, destination, progress=None, label="Загрузка", max_bytes=None):
        Path(destination).write_bytes(archive.read_bytes())
    def fake_run_checked(command, *, cwd=None, env=None):
        assert env is not None
        assert env["GIT_TERMINAL_PROMPT"] == "0"
        return "git version 2.56.1.windows.2"
    monkeypatch.setattr(runtime_manager, "_download", fake_download)
    monkeypatch.setattr(runtime_manager, "_run_checked", fake_run_checked)
    runtime_manager._ensure_git(root, temp, None)
    assert (root / "git" / "cmd" / "git.exe").read_bytes() == b"git-exe"
    assert (root / "git" / "mingw64" / "bin" / "msys-2.0.dll").is_file()
    assert (root / "git-home").is_dir()


def test_full_access_jobs_receive_local_node_and_git_paths_only(monkeypatch, tmp_path: Path):
    root = tmp_path / "sandbox"
    node, git = root / "node", root / "git"
    (node / "node_modules" / "npm" / "bin").mkdir(parents=True)
    (git / "cmd").mkdir(parents=True)
    (git / "mingw64" / "bin").mkdir(parents=True)
    (git / "usr" / "bin").mkdir(parents=True)
    (node / "node.exe").write_bytes(b"node")
    (node / "node_modules" / "npm" / "bin" / "npm-cli.js").write_text("", encoding="utf-8")
    (node / "npmrc").write_text("", encoding="utf-8")
    (git / "cmd" / "git.exe").write_bytes(b"git")
    monkeypatch.setattr(handler, "BASE", root)
    original_path = os.environ.get("PATH", "")
    full_access = handler._build_task_environment(
        output_dir=None, protect_sandbox=False, full_access=True,
    )
    entries = full_access["PATH"].split(os.pathsep)
    assert str(node) in entries
    assert str(git / "cmd") in entries
    assert str(git / "mingw64" / "bin") in entries
    assert str(git / "usr" / "bin") in entries
    assert full_access["CLOUD_AGENT_NODE_EXECUTABLE"] == str(node / "node.exe")
    assert full_access["CLOUD_AGENT_GIT_EXECUTABLE"] == str(git / "cmd" / "git.exe")
    assert full_access["GIT_CONFIG_GLOBAL"] == str(root / "git-home" / ".gitconfig")
    assert full_access["NPM_CONFIG_GLOBALCONFIG"] == str(node / "npm-global.npmrc")
    assert full_access["NPM_CONFIG_PREFIX"] == str(root / "npm-global")
    assert full_access["NPM_CONFIG_CACHE"] == str(root / "npm-cache")
    assert str(root / "npm-global") in entries
    assert os.environ.get("PATH", "") == original_path
    isolated = handler._build_task_environment(
        output_dir=None, protect_sandbox=True, full_access=False,
    )
    assert "CLOUD_AGENT_NODE_EXECUTABLE" not in isolated
    assert "CLOUD_AGENT_GIT_EXECUTABLE" not in isolated
    assert str(node) not in isolated.get("PATH", "")
    assert str(git / "cmd") not in isolated.get("PATH", "")
