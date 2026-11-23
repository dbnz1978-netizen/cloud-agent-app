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
    """Read a hosting key from the vault, with legacy plaintext fallback for migration."""
    try:
        data = json.loads(Path(config_path).read_text(encoding="utf-8"))
        reference = str(data.get("api_key_ref") or "").strip()
        key = unprotect_secret(reference) if reference else str(data.get("api_key") or "").strip()
        if key:
            return key, extract_domain(key)
    except (OSError, ValueError, TypeError, AttributeError, VaultError):
        # A stale vault reference is equivalent to an unset hosting key. This
        # can happen after the passwordless-vault transition intentionally
        # replaced an empty legacy vault. Let startup continue and ask the
        # owner to enter the hosting key again instead of aborting the app.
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
    # Remove plaintext key values left by pre-vault configurations. Both
    # encrypted references remain independent and are preserved.
    payload.pop("api_key", None)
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
    """Read the independent DCH Updater key from the protected local hosting config."""
    try:
        data = _load_local_hosting_config(Path(config_path))
        reference = str(data.get("updater_key_ref") or "").strip()
        key = unprotect_secret(reference) if reference else str(data.get("updater_key") or "").strip()
        if not key:
            return None
        domain = extract_domain(key)
        saved_domain = str(data.get("updater_domain") or "").strip().lower()
        if saved_domain and saved_domain != domain:
            raise ValueError("Домен ключа обновлятора не совпадает с сохранённым доменом.")
        return key, domain
    except (OSError, ValueError, TypeError, AttributeError, VaultError):
        return None


def save_key(config_path: Path, key: str, domain: str) -> None:
    """Store the existing handler key and preserve the independent updater key."""
    path = Path(config_path)
    old = _load_local_hosting_config(path)
    previous_reference = str(old.get("api_key_ref") or "")
    reference = protect_secret(key, label=f"Ключ обработчика хостинга: {domain}")
    payload = dict(old)
    payload.update({
        "schema_version": 2,
        "api_key_ref": reference,
        "domain": domain,
        "url": f"https://{domain}/cloud-agent/handler.php",
    })
    _write_local_hosting_config(path, payload)
    if previous_reference and previous_reference != reference:
        delete_secret_reference(previous_reference)


def save_updater_key(config_path: Path, key: str, domain: str) -> None:
    """Store DCH Updater's independent key without changing the handler API key."""
    path = Path(config_path)
    key_domain = extract_domain(key)
    expected_domain = str(domain or "").strip().lower()
    if key_domain != expected_domain:
        raise ValueError("Домен ключа обновлятора не совпадает с доменом основного сайта.")
    old = _load_local_hosting_config(path)
    previous_reference = str(old.get("updater_key_ref") or "")
    reference = protect_secret(key, label=f"Ключ обновлятора DCH: {domain}")
    payload = dict(old)
    payload.update({
        "schema_version": 2,
        "updater_key_ref": reference,
        "updater_domain": key_domain,
        "updater_url": f"https://{key_domain}/cloud-agent/updater.php",
    })
    _write_local_hosting_config(path, payload)
    if previous_reference and previous_reference != reference:
        delete_secret_reference(previous_reference)


def clear_saved_updater_key(config_path: Path) -> None:
    """Remove only the optional updater key while preserving handler settings."""
    path = Path(config_path)
    payload = _load_local_hosting_config(path)
    previous_reference = str(payload.pop("updater_key_ref", "") or "")
    payload.pop("updater_key", None)
    payload.pop("updater_domain", None)
    payload.pop("updater_url", None)
    _write_local_hosting_config(path, payload)
    if previous_reference:
        delete_secret_reference(previous_reference)
