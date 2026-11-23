from __future__ import annotations

import base64
import json
from pathlib import Path

from app.core.secret_store import configure_default_vault, lock_vault
from app.sandbox.bootstrap import (
    read_saved_key, read_saved_updater_key, save_key, save_updater_key,
    clear_saved_updater_key,
)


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


def _hosting_key(domain: str, marker: str) -> str:
    encoded = base64.b64encode(domain.encode("utf-8")).decode("ascii")
    signature = "f" if marker != "f" else "e"
    return f"{marker * 64}.{encoded}.{signature * 64}"


def test_updater_key_is_independent_and_survives_handler_key_updates(tmp_path: Path):
    vault_path = tmp_path / "data" / "vault" / "secrets.vault"
    vault = configure_default_vault(vault_path)
    vault.unlock_automatic()
    config_path = tmp_path / "sandbox" / "sbx_config.json"
    domain = "site.example"
    handler_key = _hosting_key(domain, "a")
    updater_key = _hosting_key(domain, "b")
    replacement_handler_key = _hosting_key(domain, "c")

    try:
        save_key(config_path, handler_key, domain)
        save_updater_key(config_path, updater_key, domain)
        assert read_saved_key(config_path) == (handler_key, domain)
        assert read_saved_updater_key(config_path) == (updater_key, domain)

        save_key(config_path, replacement_handler_key, domain)
        assert read_saved_key(config_path) == (replacement_handler_key, domain)
        assert read_saved_updater_key(config_path) == (updater_key, domain)

        clear_saved_updater_key(config_path)
        assert read_saved_key(config_path) == (replacement_handler_key, domain)
        assert read_saved_updater_key(config_path) is None
    finally:
        lock_vault()
        configure_default_vault(None)
