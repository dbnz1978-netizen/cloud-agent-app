from __future__ import annotations

import base64
import json
import os
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from app.core.secret_store import (
    VaultError,
    delete_secret_reference,
    protect_secret,
    unprotect_secret,
)


def extract_domain(api_key: str) -> str:
    """Validate the existing three-part hosting-handler key and extract its domain."""
    parts = str(api_key or "").strip().split(".")
    if len(parts) != 3:
        raise ValueError("Ключ должен состоять из трёх частей, разделённых точками.")
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        domain = base64.b64decode(payload, validate=True).decode("utf-8").strip()
    except Exception as exc:
        raise ValueError("Не удалось прочитать домен из ключа хостинга.") from exc
    if not domain or any(ch.isspace() for ch in domain) or any(ch in domain for ch in "/\\?#@") or "://" in domain:
        raise ValueError("В ключе указан некорректный домен обработчика.")
    parsed = urlsplit("https://" + domain)
    if not parsed.hostname or parsed.netloc != domain or parsed.port not in (None, 443):
        raise ValueError("Домен внутри ключа имеет неверный формат.")
    return domain


def read_saved_key(config_path: Path) -> tuple[str, str] | None:
    """Read the single hosting credential, migrating legacy references in priority order.

    The old updater key is preferred over the old handler key because it is
    the credential minted by updater.php and already authorizes provisioning.
    """
    try:
        data = _load_local_hosting_config(Path(config_path))
        candidates = (
            ("site_key_ref", "site_key"),
            ("updater_key_ref", "updater_key"),
            ("api_key_ref", "api_key"),
        )
        for reference_field, plain_field in candidates:
            reference = str(data.get(reference_field) or "").strip()
            key = unprotect_secret(reference) if reference else str(data.get(plain_field) or "").strip()
            if not key:
                continue
            domain = extract_domain(key)
            saved_domain = str(data.get("domain") or data.get("updater_domain") or "").strip().lower()
            if saved_domain and saved_domain != domain:
                continue
            return key, domain
    except (OSError, ValueError, TypeError, AttributeError, VaultError):
        pass
    return None

def _load_local_hosting_config(path: Path) -> dict:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _write_local_hosting_config(path: Path, payload: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(payload)
    # Never retain plaintext credentials in the local hosting configuration.
    for field in ("api_key", "updater_key", "site_key"):
        payload.pop(field, None)
    fd, temporary = tempfile.mkstemp(prefix=".sbx-config-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def read_saved_updater_key(config_path: Path) -> tuple[str, str] | None:
    """Backward-compatible alias: there is now only one hosting key."""
    return read_saved_key(config_path)


def save_key(config_path: Path, key: str, domain: str) -> None:
    """Store the single per-site hosting key in the protected secret vault."""
    path = Path(config_path)
    key_domain = extract_domain(key)
    expected_domain = str(domain or "").strip().lower()
    if key_domain != expected_domain:
        raise ValueError("Домен ключа хостинга не совпадает с адресом сайта.")

    old = _load_local_hosting_config(path)
    previous_references = {
        str(old.get(field) or "").strip()
        for field in ("site_key_ref", "api_key_ref", "updater_key_ref")
        if str(old.get(field) or "").strip()
    }
    reference = protect_secret(key, label=f"Единый ключ хостинга Cloud Agent: {domain}")
    payload = dict(old)
    for field in ("api_key_ref", "updater_key_ref", "updater_domain", "updater_url", "api_key", "updater_key", "site_key"):
        payload.pop(field, None)
    payload.update({
        "schema_version": 3,
        "site_key_ref": reference,
        "domain": key_domain,
        "url": f"https://{key_domain}/cloud-agent/handler.php",
    })
    _write_local_hosting_config(path, payload)
    for previous_reference in previous_references:
        if previous_reference != reference:
            delete_secret_reference(previous_reference)


def save_updater_key(config_path: Path, key: str, domain: str) -> None:
    """Backward-compatible alias to the unified hosting-key saver."""
    save_key(config_path, key, domain)


def clear_saved_updater_key(config_path: Path) -> None:
    """Remove only obsolete updater-only metadata; preserve the unified key."""
    path = Path(config_path)
    payload = _load_local_hosting_config(path)
    old_reference = str(payload.pop("updater_key_ref", "") or "")
    payload.pop("updater_key", None)
    payload.pop("updater_domain", None)
    payload.pop("updater_url", None)
    _write_local_hosting_config(path, payload)
    if old_reference and old_reference != str(payload.get("site_key_ref") or ""):
        delete_secret_reference(old_reference)
