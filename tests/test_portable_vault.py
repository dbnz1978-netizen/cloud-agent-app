from __future__ import annotations

import base64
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
from app.core.config import ConfigStore
from app.core.secret_migration import migrate_legacy_secrets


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


def test_legacy_config_and_hosting_key_migrate_without_plaintext(tmp_path: Path, unlocked_vault: Path):
    config = ConfigStore(tmp_path / "config.json")
    token = "legacy-github-token-plaintext"
    config.save({
        "cloud_agent": {
            "token_enc": token,
            "streams": [{"id": "site-a", "token_enc": token + "-stream", "handler_key_enc": token + "-handler"}],
        },
        "updates": {"access_token_enc": token + "-updates"},
    })

    domain = "example.com"
    encoded = base64.b64encode(domain.encode("utf-8")).decode("ascii").rstrip("=")
    host_key = f"header.{encoded}.signature"
    hosting_path = tmp_path / "sandbox" / "sbx_config.json"
    hosting_path.parent.mkdir()
    hosting_path.write_text(json.dumps({
        "api_key": host_key, "domain": domain, "url": f"https://{domain}/handler.php"
    }), encoding="utf-8")

    report = migrate_legacy_secrets(config, hosting_path)
    assert report["migrated"] == 5
    assert report["warnings"] == []

    current = config.snapshot()
    assert unprotect_secret(current["cloud_agent"]["token_enc"]) == token
    assert unprotect_secret(current["cloud_agent"]["streams"][0]["token_enc"]) == token + "-stream"
    assert unprotect_secret(current["cloud_agent"]["streams"][0]["handler_key_enc"]) == token + "-handler"
    assert unprotect_secret(current["updates"]["access_token_enc"]) == token + "-updates"

    saved_host = json.loads(hosting_path.read_text(encoding="utf-8"))
    assert "api_key" not in saved_host
    assert unprotect_secret(saved_host["site_key_ref"]) == host_key
    assert host_key not in hosting_path.read_text(encoding="utf-8")
    assert token not in (tmp_path / "config.json").read_text(encoding="utf-8")
