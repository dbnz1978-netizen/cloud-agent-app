from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from app.core.secret_store import (
    PortableVault,
    VaultError,
    VaultLockedError,
    VaultUnlockError,
    configure_default_vault,
    create_vault,
    lock_vault,
    protect_secret,
    unprotect_secret,
)
from app.core.config import ConfigStore
from app.core.secret_migration import migrate_legacy_secrets
from app.sandbox.bootstrap import extract_domain


PASSWORD = "Portable master passphrase 2026!"


@pytest.fixture
def unlocked_vault(tmp_path: Path):
    path = tmp_path / "CloudAgent" / "data" / "vault" / "secrets.vault"
    configure_default_vault(path)
    create_vault(PASSWORD, path)
    try:
        yield path
    finally:
        lock_vault()
        configure_default_vault(None)


def test_encrypted_vault_can_be_moved_with_portable_folder(tmp_path: Path, unlocked_vault: Path):
    reference_one = protect_secret("provider-api-key-value", "Qwen API key")
    reference_two = protect_secret("ftp-password-value", "FTP password")
    original = unlocked_vault.read_text(encoding="utf-8")
    assert "provider-api-key-value" not in original
    assert "ftp-password-value" not in original
    assert PASSWORD not in original

    lock_vault()
    moved_root = tmp_path / "USB" / "CloudAgent"
    moved_vault_path = moved_root / "data" / "vault" / "secrets.vault"
    moved_vault_path.parent.mkdir(parents=True)
    shutil.copy2(unlocked_vault, moved_vault_path)

    moved_vault = PortableVault(moved_vault_path)
    moved_vault.unlock(PASSWORD)
    assert moved_vault.get(reference_one) == "provider-api-key-value"
    assert moved_vault.get(reference_two) == "ftp-password-value"
    moved_vault.lock()


def test_wrong_master_password_does_not_unlock_vault(unlocked_vault: Path):
    lock_vault()
    vault = PortableVault(unlocked_vault)
    with pytest.raises(VaultUnlockError):
        vault.unlock("Wrong master passphrase 2026!")
    assert not vault.unlocked


def test_tampered_vault_ciphertext_is_rejected(tmp_path: Path):
    path = tmp_path / "secrets.vault"
    vault = PortableVault(path)
    vault.create(PASSWORD)
    vault.lock()
    document = json.loads(path.read_text(encoding="utf-8"))
    ciphertext = document["cipher"]["ciphertext"]
    document["cipher"]["ciphertext"] = ("A" if ciphertext[0] != "A" else "B") + ciphertext[1:]
    path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises((VaultUnlockError, VaultError)):
        PortableVault(path).unlock(PASSWORD)


def test_master_password_can_be_changed_without_losing_secrets(unlocked_vault: Path):
    reference = protect_secret("retained-api-secret")
    vault = PortableVault(unlocked_vault)
    # Unlock a second object to ensure the password change persists to disk.
    vault.unlock(PASSWORD)
    vault.change_password("Another master password 2026!")
    vault.lock()

    with pytest.raises(VaultUnlockError):
        PortableVault(unlocked_vault).unlock(PASSWORD)
    moved = PortableVault(unlocked_vault)
    moved.unlock("Another master password 2026!")
    assert moved.get(reference) == "retained-api-secret"
    moved.lock()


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
    import base64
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
    assert unprotect_secret(saved_host["api_key_ref"]) == host_key
    assert host_key not in hosting_path.read_text(encoding="utf-8")
    assert token not in (tmp_path / "config.json").read_text(encoding="utf-8")


def test_short_master_password_is_rejected(tmp_path: Path):
    with pytest.raises(VaultError, match="12 символов"):
        PortableVault(tmp_path / "vault.json").create("too-short")
