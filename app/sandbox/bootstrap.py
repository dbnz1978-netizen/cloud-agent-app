from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from urllib.parse import urlsplit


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
    try:
        data = json.loads(Path(config_path).read_text(encoding="utf-8"))
        key = str(data.get("api_key") or "").strip()
        if key:
            return key, extract_domain(key)
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return None


def save_key(config_path: Path, key: str, domain: str) -> None:
    path = Path(config_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"api_key": key, "domain": domain, "url": f"https://{domain}/handler.php"}
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, path)
