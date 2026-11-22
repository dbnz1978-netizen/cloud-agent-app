from __future__ import annotations

import json
from pathlib import Path

from app.core.secret_store import configure_default_vault, lock_vault
from app.sandbox.bootstrap import read_saved_key


def test_missing_hosting_key_vault_reference_does_not_abort_startup(tmp_path: Path):
    vault_path = tmp_path / "data" / "vault" / "secrets.vault"
    vault = configure_default_vault(vault_path)
    vault.unlock_automatic()

    config_path = tmp_path / "sandbox" / "sbx_config.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        json.dumps({
            "schema_version": 2,
            "api_key_ref": "vault:v1:" + ("a" * 32),
            "domain": "example.com",
            "url": "https://example.com/handler.php",
        }),
        encoding="utf-8",
    )

    try:
        # A reference to a key that is not present in the (new/empty) vault
        # must behave like an unconfigured connection, not a fatal exception.
        assert read_saved_key(config_path) is None
    finally:
        lock_vault()
