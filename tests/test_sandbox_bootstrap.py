from __future__ import annotations

import base64
import json
from pathlib import Path

from app.core.secret_store import configure_default_vault, lock_vault
from app.sandbox.bootstrap import clear_saved_key, read_saved_key, save_key


def _hosting_key(domain: str, marker: str = "a") -> str:
    encoded = base64.b64encode(domain.encode("utf-8")).decode("ascii")
    signature = "f" if marker != "f" else "e"
    return f"{marker * 64}.{encoded}.{signature * 64}"


def test_missing_or_legacy_hosting_reference_is_treated_as_unconfigured(tmp_path: Path):
    vault_path = tmp_path / "data" / "vault" / "secrets.vault"
    configure_default_vault(vault_path).unlock_automatic()
    config_path = tmp_path / "sandbox" / "sbx_config.json"
    config_path.parent.mkdir(parents=True)
    original = {
        "schema_version": 2,
        "api_key_ref": "vault:v1:" + ("a" * 32),
        "updater_key_ref": "vault:v1:" + ("b" * 32),
        "domain": "example.com",
        "url": "https://example.com/handler.php",
    }
    config_path.write_text(json.dumps(original), encoding="utf-8")
    try:
        # The new application does not migrate old key names or rewrite this file.
        assert read_saved_key(config_path) is None
        assert json.loads(config_path.read_text(encoding="utf-8")) == original
    finally:
        lock_vault()
        configure_default_vault(None)


def test_manually_entered_hosting_key_is_stored_and_can_be_cleared(tmp_path: Path):
    vault_path = tmp_path / "data" / "vault" / "secrets.vault"
    configure_default_vault(vault_path).unlock_automatic()
    config_path = tmp_path / "sandbox" / "sbx_config.json"
    key = _hosting_key("site.example")
    try:
        save_key(config_path, key, "site.example")
        saved = json.loads(config_path.read_text(encoding="utf-8"))
        assert saved["schema_version"] == 3
        assert saved["domain"] == "site.example"
        assert "site_key_ref" in saved
        assert "api_key" not in saved
        assert read_saved_key(config_path) == (key, "site.example")

        clear_saved_key(config_path)
        assert read_saved_key(config_path) is None
    finally:
        lock_vault()
        configure_default_vault(None)
