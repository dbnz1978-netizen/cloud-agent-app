from __future__ import annotations

"""One-time migration of legacy Cloud Agent credentials into the portable vault."""

import json
import os
import tempfile
from pathlib import Path

from app.core.secret_store import protect_secret, unprotect_secret, is_vault_reference
from app.sandbox.bootstrap import read_saved_key, save_key


def migrate_legacy_secrets(config, hosting_config_path: Path) -> dict:
    """Move DPAPI/plain legacy credentials into the portable encrypted vault.

    The old value remains in place if decryption or vault writing fails. The
    hosting handler key is rewritten without its plaintext value only after a
    vault reference has been persisted successfully.
    """
    migrated = 0
    warnings: list[str] = []
    snapshot = config.snapshot()
    cloud = dict(snapshot.get("cloud_agent") or {})
    updates = dict(snapshot.get("updates") or {})
    cloud_changed = False
    updates_changed = False

    def migrate_field(value: object, label: str) -> object:
        nonlocal migrated
        stored = str(value or "")
        if not stored or is_vault_reference(stored):
            return value
        try:
            plain = unprotect_secret(stored)
            if not plain:
                return ""
            reference = protect_secret(plain, label=label)
            migrated += 1
            return reference
        except Exception as exc:
            warnings.append(f"{label}: не удалось перенести старый секрет ({type(exc).__name__}).")
            return stored

    old_main = cloud.get("token_enc")
    new_main = migrate_field(old_main, "Основной GitHub Token")
    if new_main != old_main:
        cloud["token_enc"] = new_main
        cloud_changed = True

    streams = cloud.get("streams")
    if isinstance(streams, list):
        migrated_streams = []
        for index, raw_record in enumerate(streams):
            if not isinstance(raw_record, dict):
                migrated_streams.append(raw_record)
                continue
            record = dict(raw_record)
            for field, title in (
                ("token_enc", f"GitHub Token потока {index + 1}"),
                ("handler_key_enc", f"Ключ обработчика потока {index + 1}"),
            ):
                old = record.get(field)
                new = migrate_field(old, title)
                if new != old:
                    record[field] = new
                    cloud_changed = True
            migrated_streams.append(record)
        if cloud_changed:
            cloud["streams"] = migrated_streams

    old_update = updates.get("access_token_enc")
    new_update = migrate_field(old_update, "Токен обновлений GitHub")
    if new_update != old_update:
        updates["access_token_enc"] = new_update
        updates_changed = True

    patch = {}
    if cloud_changed:
        patch["cloud_agent"] = cloud
    if updates_changed:
        patch["updates"] = updates
    if patch:
        config.save(patch)

    host_path = Path(hosting_config_path)
    try:
        if host_path.is_file() and not host_path.is_symlink():
            document = json.loads(host_path.read_text(encoding="utf-8"))
            if isinstance(document, dict) and document.get("api_key") and not document.get("api_key_ref"):
                saved = read_saved_key(host_path)
                if saved:
                    save_key(host_path, saved[0], saved[1])
                    migrated += 1
    except Exception as exc:
        warnings.append(f"Ключ обработчика хостинга: не удалось перенести старый секрет ({type(exc).__name__}).")

    return {"migrated": migrated, "warnings": warnings}
