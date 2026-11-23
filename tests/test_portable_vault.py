from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from app.core.secret_store import (
    PortableVault,
    VaultError,
    VaultLockedError,
    configure_default_vault,
    lock_vault,
    protect_secret,
    unprotect_secret,
)


PASSWORD = "Old password only for testing legacy-vault deletion!"


@pytest.fixture
def unlocked_vault(tmp_path: Path):
    path = tmp_path / "CloudAgent" / "data" / "vault" / "secrets.vault"
    configure_default_vault(path).unlock_automatic()
    try:
        yield path
    finally:
        lock_vault()
        configure_default_vault(None)


def test_passwordless_vault_moves_with_the_complete_portable_folder(tmp_path: Path, unlocked_vault: Path):
    reference_one = protect_secret("provider-api-key-value", "Qwen API key")
    reference_two = protect_secret("ftp-password-value", "FTP password")
    original = unlocked_vault.read_text(encoding="utf-8")
    assert "provider-api-key-value" not in original
    assert "ftp-password-value" not in original

    key_path = unlocked_vault.with_name(unlocked_vault.name + ".key")
    assert key_path.is_file()
    assert len(key_path.read_bytes()) == 32

    lock_vault()
    moved_root = tmp_path / "USB" / "CloudAgent"
    moved_vault_path = moved_root / "data" / "vault" / "secrets.vault"
    moved_vault_path.parent.mkdir(parents=True)
    shutil.copy2(unlocked_vault, moved_vault_path)
    shutil.copy2(key_path, moved_vault_path.with_name(moved_vault_path.name + ".key"))

    moved_vault = PortableVault(moved_vault_path)
    moved_vault.unlock_automatic()
    assert moved_vault.get(reference_one) == "provider-api-key-value"
    assert moved_vault.get(reference_two) == "ftp-password-value"
    moved_vault.lock()


def test_automatic_unlock_creates_a_vault_without_any_password(tmp_path: Path):
    path = tmp_path / "fresh" / "secrets.vault"
    vault = PortableVault(path)
    vault.unlock_automatic()
    assert vault.unlocked
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == 2
    assert path.with_name(path.name + ".key").is_file()
    vault.lock()
    PortableVault(path).unlock_automatic()


def test_old_password_vault_is_deleted_and_replaced_without_a_backup(tmp_path: Path):
    path = tmp_path / "data" / "vault" / "secrets.vault"
    legacy = PortableVault(path)
    legacy.create(PASSWORD)
    legacy.lock()

    current = PortableVault(path)
    current.unlock_automatic()

    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["version"] == 2
    assert current.unlocked
    assert path.with_name(path.name + ".key").is_file()
    assert not list(path.parent.glob("*.legacy*"))
    assert not list(path.parent.glob("*.backup*"))
    remaining = {item.name for item in path.parent.iterdir()}
    assert remaining == {path.name, path.name + ".key"}
    current.lock()


def test_tampered_passwordless_vault_is_rejected(tmp_path: Path):
    path = tmp_path / "secrets.vault"
    vault = PortableVault(path)
    vault.create_automatic()
    vault.lock()
    document = json.loads(path.read_text(encoding="utf-8"))
    ciphertext = document["cipher"]["ciphertext"]
    document["cipher"]["ciphertext"] = ("A" if ciphertext[0] != "A" else "B") + ciphertext[1:]
    path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(VaultError):
        PortableVault(path).unlock_automatic()


def test_locked_vault_never_returns_secret_values(unlocked_vault: Path):
    reference = protect_secret("hidden-secret")
    lock_vault()
    with pytest.raises(VaultLockedError):
        unprotect_secret(reference)


