from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests


MANAGED_FILES = ("dch-updater.php", "handler.php", "handler_security.php")
DEFAULT_TIMEOUT = (12, 90)


class ServerComponentsError(RuntimeError):
    pass


def component_bundle_root() -> Path:
    """Find bundled DCH component files in both source and PyInstaller builds."""
    module_root = Path(__file__).resolve().parents[2]
    candidates = [module_root / "server_components" / "dch_site_handler"]
    try:
        import sys
        bundle_root = Path(getattr(sys, "_MEIPASS", ""))
        if str(bundle_root) not in {"", "."}:
            candidates.insert(0, bundle_root / "server_components" / "dch_site_handler")
    except Exception:
        pass
    for candidate in candidates:
        if (candidate / "manifest.json").is_file():
            return candidate
    raise ServerComponentsError(
        "В комплекте Cloud Agent не найден пакет DCH Site Handler. "
        "Переустанови актуальную версию приложения."
    )


def _key_domain(key: str) -> str:
    parts = str(key or "").strip().split(".")
    if len(parts) != 3 or not re.fullmatch(r"[a-f0-9]{64}", parts[0]) \
            or not re.fullmatch(r"[a-f0-9]{64}", parts[2]):
        raise ServerComponentsError("Ключ обновлятора или обработчика имеет неверный формат.")
    try:
        raw_domain = base64.b64decode(parts[1] + "=" * (-len(parts[1]) % 4), validate=True)
        domain = raw_domain.decode("utf-8").strip().lower()
    except Exception as exc:
        raise ServerComponentsError("Не удалось прочитать домен из ключа хостинга.") from exc
    if not domain or len(domain) > 253 or any(ch.isspace() for ch in domain):
        raise ServerComponentsError("Ключ хостинга содержит некорректный домен.")
    parsed = urlsplit("https://" + domain)
    if parsed.hostname != domain or parsed.netloc != domain or parsed.path or parsed.query or parsed.fragment:
        raise ServerComponentsError("Домен внутри ключа хостинга имеет неверный формат.")
    return domain


def _load_bundle(root: Path | None = None) -> dict[str, Any]:
    bundle_root = Path(root) if root is not None else component_bundle_root()
    manifest_path = bundle_root / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ServerComponentsError(f"Не удалось прочитать манифест PHP-компонентов: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("schema") != "dch-site-handler-package/v1":
        raise ServerComponentsError("Манифест PHP-компонентов имеет неподдерживаемую схему.")
    files = manifest.get("files")
    if not isinstance(files, dict) or set(files) != set(MANAGED_FILES):
        raise ServerComponentsError("Манифест должен описывать все три обязательных PHP-файла.")
    loaded: dict[str, bytes] = {}
    for name in MANAGED_FILES:
        entry = files.get(name)
        if not isinstance(entry, dict):
            raise ServerComponentsError(f"В манифесте отсутствует описание {name}.")
        relative = Path(str(entry.get("path") or ""))
        if relative.is_absolute() or ".." in relative.parts:
            raise ServerComponentsError(f"Недопустимый путь серверного компонента: {name}.")
        source = (bundle_root / relative).resolve()
        if not source.is_relative_to(bundle_root.resolve()) or not source.is_file():
            raise ServerComponentsError(f"В пакете отсутствует файл {name}.")
        content = source.read_bytes()
        digest = hashlib.sha256(content).hexdigest()
        expected = str(entry.get("sha256") or "").lower()
        if not re.fullmatch(r"[a-f0-9]{64}", expected) or digest != expected:
            raise ServerComponentsError(f"Контрольная сумма встроенного файла {name} не совпадает с манифестом.")
        loaded[name] = content
    handler_version = str(manifest.get("handler_version") or "")
    updater_version = str(manifest.get("updater_version") or "")
    if not re.fullmatch(r"\d+\.\d+\.\d+", handler_version) \
            or not re.fullmatch(r"\d+\.\d+\.\d+", updater_version):
        raise ServerComponentsError("В манифесте указаны некорректные версии обработчика или обновлятора.")
    return {
        "root": bundle_root,
        "manifest": manifest,
        "files": loaded,
        "handler_version": handler_version,
        "updater_version": updater_version,
    }


class DchUpdaterClient:
    """Authenticated HTTPS client for the standalone dch-updater.php endpoint."""

    def __init__(self, domain: str, updater_key: str, session=None, timeout=DEFAULT_TIMEOUT):
        key_domain = _key_domain(updater_key)
        expected_domain = str(domain or "").strip().lower()
        if expected_domain and key_domain != expected_domain:
            raise ServerComponentsError("Домен ключа обновлятора не совпадает с адресом сайта.")
        self.domain = key_domain
        self.url = f"https://{key_domain}/dch-updater.php"
        self.key = str(updater_key).strip()
        self.session = session or requests.Session()
        self.timeout = timeout

    def call(self, payload: dict) -> dict:
        try:
            response = self.session.post(
                self.url,
                json=payload,
                headers={
                    "X-DCH-Updater-Key": self.key,
                    "Accept": "application/json",
                    "User-Agent": "Cloud-Agent-DCH-Updater/1",
                },
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise ServerComponentsError(
                f"Не удалось подключиться к {self.domain}/dch-updater.php: {exc}"
            ) from exc
        try:
            data = response.json()
        except ValueError as exc:
            excerpt = (response.text or "").strip().replace("\r", " ").replace("\n", " ")[:220]
            raise ServerComponentsError(
                f"Обновлятор вернул не JSON (HTTP {response.status_code}): {excerpt or 'пустой ответ'}"
            ) from exc
        if not isinstance(data, dict):
            raise ServerComponentsError("Обновлятор вернул ответ неожиданного формата.")
        if response.status_code >= 400 or data.get("ok") is not True:
            message = str(data.get("message") or f"HTTP {response.status_code}")
            raise ServerComponentsError(message)
        return data

    def close(self) -> None:
        close = getattr(self.session, "close", None)
        if callable(close):
            close()


class ServerComponentsSynchronizer:
    """Check and reconcile one hosting's server-side DCH component package."""

    def __init__(self, bundle_root: Path | None = None, session_factory=None):
        self.bundle_root = Path(bundle_root) if bundle_root is not None else None
        self.session_factory = session_factory or requests.Session

    @staticmethod
    def _files_match(status: dict, bundle: dict) -> tuple[bool, list[str]]:
        installed = status.get("files")
        if not isinstance(installed, dict):
            return False, list(MANAGED_FILES)
        missing = []
        for name in MANAGED_FILES:
            expected = bundle["manifest"]["files"][name]["sha256"]
            actual = installed.get(name)
            if not isinstance(actual, dict) or actual.get("exists") is not True \
                    or actual.get("readable") is not True or actual.get("syntax_ok") is not True \
                    or str(actual.get("sha256") or "").lower() != expected:
                missing.append(name)
        return not missing, missing

    @staticmethod
    def _check_handler_api(domain: str, handler_key: str, expected_version: str) -> dict:
        if not handler_key:
            return {"status": "skipped", "message": "Ключ основного обработчика не задан; проверены наличие, SHA-256 и PHP-синтаксис."}
        if _key_domain(handler_key) != domain:
            raise ServerComponentsError("Домен ключа основного обработчика не совпадает с доменом сайта.")
        try:
            response = requests.post(
                f"https://{domain}/handler.php",
                data={"dch_action": "handler_capabilities_v2"},
                headers={"X-API-Key": handler_key, "Accept": "application/json"},
                timeout=(12, 45),
            )
            data = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise ServerComponentsError(f"Не удалось проверить работу handler.php после установки: {exc}") from exc
        if response.status_code >= 400 or not isinstance(data, dict) or data.get("ok") is not True:
            message = str(data.get("message") if isinstance(data, dict) else "") or f"HTTP {response.status_code}"
            raise ServerComponentsError(f"Проверка handler.php не пройдена: {message}")
        actual = str((((data.get("capabilities") or {}).get("handler") or {}).get("version")) or "")
        if actual != expected_version:
            raise ServerComponentsError(
                f"handler.php отвечает с версией {actual or 'неизвестна'}, ожидалась {expected_version}."
            )
        return {"status": "ok", "version": actual}

    def sync_site(self, target: dict) -> dict:
        stream_id = str(target.get("id") or "site")
        name = str(target.get("name") or stream_id)
        updater_key = str(target.get("updater_key") or "").strip()
        handler_key = str(target.get("handler_key") or "").strip()
        if not updater_key:
            return {
                "id": stream_id, "name": name, "status": "setup_required",
                "message": "Не задан ключ DCH Updater. Загрузите dch-updater.php, откройте его один раз по HTTPS и сохраните показанный ключ в настройках сайта.",
            }
        client = None
        backup_id = ""
        changed = False
        try:
            bundle = _load_bundle(self.bundle_root)
            domain = _key_domain(updater_key)
            if target.get("domain") and str(target["domain"]).strip().lower() != domain:
                raise ServerComponentsError("Домен ключа обновлятора не совпадает с настроенным сайтом.")
            if handler_key and _key_domain(handler_key) != domain:
                raise ServerComponentsError("Ключ основного обработчика относится к другому домену.")
            client = DchUpdaterClient(domain, updater_key, session=self.session_factory())
            status_response = client.call({"op": "status"})
            current_status = status_response
            matched, differences = self._files_match(current_status, bundle)
            changed_files = list(differences)
            if not matched:
                files_payload = {}
                for file_name, content in bundle["files"].items():
                    files_payload[file_name] = {
                        "content_base64": base64.b64encode(content).decode("ascii"),
                        "sha256": hashlib.sha256(content).hexdigest(),
                    }
                install_response = client.call({
                    "op": "install",
                    "handler_version": bundle["handler_version"],
                    "updater_version": bundle["updater_version"],
                    "files": files_payload,
                })
                backup_id = str(install_response.get("backup_id") or "")
                changed = True
                current_status = client.call({"op": "status"})
                matched, differences = self._files_match(current_status, bundle)
                if not matched:
                    raise ServerComponentsError(
                        "После установки контрольная проверка не пройдена: " + ", ".join(differences)
                    )
            api_check = self._check_handler_api(domain, handler_key, bundle["handler_version"])
            file_status = current_status.get("files") if isinstance(current_status, dict) else {}
            return {
                "id": stream_id, "name": name,
                "status": "updated" if changed else "ok",
                "domain": domain,
                "handler_version": bundle["handler_version"],
                "updater_version": bundle["updater_version"],
                "api_check": api_check,
                "changed_files": changed_files if changed else [],
                "backup_id": backup_id,
                "files": file_status,
                "message": (
                    f"Обработчики обновлены до {bundle['handler_version']}."
                    if changed else f"Серверные компоненты уже актуальны: {bundle['handler_version']}."
                ),
            }
        except Exception as exc:
            rollback_error = ""
            rollback_attempted = bool(changed and backup_id and client is not None)
            if rollback_attempted:
                try:
                    client.call({"op": "rollback", "backup_id": backup_id})
                except Exception as rollback_exc:
                    rollback_error = str(rollback_exc)
                    logging.exception("DCH updater rollback failed for %s", target.get("domain") or stream_id)
            message = str(exc)
            if rollback_error:
                message += f"; автоматический откат тоже завершился ошибкой: {rollback_error}"
            elif rollback_attempted:
                message += "; предыдущая версия серверных файлов восстановлена."
            return {
                "id": stream_id, "name": name, "status": "error",
                "domain": str(target.get("domain") or ""),
                "error": f"{type(exc).__name__}: {message}",
                "rollback_attempted": rollback_attempted,
                "rollback_error": rollback_error,
                "message": message,
            }
        finally:
            if client is not None:
                client.close()

    def sync_many(self, targets: list[dict]) -> list[dict]:
        return [self.sync_site(target) for target in targets]
