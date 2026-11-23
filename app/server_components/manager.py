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


# Exactly three files are installed on every site. The other two groups below
# are used only to migrate older installations and are never left on the host.
MANAGED_FILES = (
    "cloud-agent/handler_security.php",
    "cloud-agent/handler.php",
    "cloud-agent/updater.php",
)
MIGRATION_FILES = (
    "cloud-agent/handler_security.php",
    "cloud-agent/handler.php",
    "cloud-agent/updater.php",
    "handler_security.php",
    "handler.php",
    "dch-updater.php",
)
LEGACY_MANAGED_FILES = ("dch-updater.php", "handler.php", "handler_security.php")
DEFAULT_TIMEOUT = (12, 90)
NEW_UPDATER_ENDPOINT = "/cloud-agent/updater.php"
OLD_UPDATER_ENDPOINT = "/dch-updater.php"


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
    if not isinstance(manifest, dict) or manifest.get("schema") != "dch-site-handler-package/v3":
        raise ServerComponentsError("Манифест PHP-компонентов имеет неподдерживаемую схему.")
    groups = {
        "files": MANAGED_FILES,
        "migration_files": MIGRATION_FILES,
        "legacy_files": LEGACY_MANAGED_FILES,
    }
    loaded: dict[str, dict[str, bytes]] = {}
    root_resolved = bundle_root.resolve()
    for group, expected_names in groups.items():
        entries = manifest.get(group)
        if not isinstance(entries, dict) or set(entries) != set(expected_names):
            raise ServerComponentsError(
                f"Манифест {group} должен описывать ровно {len(expected_names)} файлов."
            )
        loaded[group] = {}
        for name in expected_names:
            entry = entries.get(name)
            if not isinstance(entry, dict):
                raise ServerComponentsError(f"В манифесте отсутствует описание {name}.")
            relative = Path(str(entry.get("path") or ""))
            if relative.is_absolute() or ".." in relative.parts or not relative.parts:
                raise ServerComponentsError(f"Недопустимый путь серверного компонента: {name}.")
            source = (bundle_root / relative).resolve()
            if not source.is_relative_to(root_resolved) or not source.is_file():
                raise ServerComponentsError(f"В пакете отсутствует файл {name}.")
            content = source.read_bytes()
            digest = hashlib.sha256(content).hexdigest()
            expected = str(entry.get("sha256") or "").lower()
            if not re.fullmatch(r"[a-f0-9]{64}", expected) or digest != expected:
                raise ServerComponentsError(f"Контрольная сумма встроенного файла {name} не совпадает с манифестом.")
            loaded[group][name] = content

    handler_version = str(manifest.get("handler_version") or "")
    updater_version = str(manifest.get("updater_version") or "")
    if not re.fullmatch(r"\d+\.\d+\.\d+", handler_version) \
            or not re.fullmatch(r"\d+\.\d+\.\d+", updater_version):
        raise ServerComponentsError("В манифесте указаны некорректные версии обработчика или обновлятора.")
    return {
        "root": bundle_root,
        "manifest": manifest,
        "files": loaded["files"],
        "migration_files": loaded["migration_files"],
        "legacy_files": loaded["legacy_files"],
        "handler_version": handler_version,
        "updater_version": updater_version,
    }


class DchUpdaterClient:
    """Authenticated HTTPS client for the namespaced standalone DCH updater."""

    def __init__(self, domain: str, updater_key: str, session=None, timeout=DEFAULT_TIMEOUT):
        key_domain = _key_domain(updater_key)
        expected_domain = str(domain or "").strip().lower()
        if expected_domain and key_domain != expected_domain:
            raise ServerComponentsError("Домен ключа обновлятора не совпадает с адресом сайта.")
        self.domain = key_domain
        self.endpoint = NEW_UPDATER_ENDPOINT
        self.url = f"https://{key_domain}{self.endpoint}"
        self.key = str(updater_key).strip()
        self.session = session or requests.Session()
        self.timeout = timeout

    def set_endpoint(self, endpoint: str) -> None:
        if endpoint not in {NEW_UPDATER_ENDPOINT, OLD_UPDATER_ENDPOINT}:
            raise ValueError("Unsupported DCH updater endpoint.")
        self.endpoint = endpoint
        self.url = f"https://{self.domain}{endpoint}"

    def call(self, payload: dict) -> dict:
        try:
            response = self.session.post(
                self.url,
                json=payload,
                headers={
                    "X-DCH-Updater-Key": self.key,
                    "Accept": "application/json",
                    "User-Agent": "Cloud-Agent-DCH-Updater/2",
                },
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise ServerComponentsError(
                f"Не удалось подключиться к {self.domain}{self.endpoint}: {exc}"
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
    """Keep exactly three Cloud Agent PHP files installed in /cloud-agent/."""

    def __init__(self, bundle_root: Path | None = None, session_factory=None):
        self.bundle_root = Path(bundle_root) if bundle_root is not None else None
        self.session_factory = session_factory or requests.Session

    @staticmethod
    def _files_match(status: dict, bundle: dict, group: str = "files") -> tuple[bool, list[str]]:
        names = {
            "files": MANAGED_FILES,
            "migration_files": MIGRATION_FILES,
            "legacy_files": LEGACY_MANAGED_FILES,
        }[group]
        entries = bundle["manifest"][group]
        installed = status.get("files")
        if not isinstance(installed, dict):
            return False, list(names)
        missing = []
        for name in names:
            expected = entries[name]["sha256"]
            actual = installed.get(name)
            if not isinstance(actual, dict) or actual.get("exists") is not True \
                    or actual.get("readable") is not True or actual.get("syntax_ok") is not True \
                    or str(actual.get("sha256") or "").lower() != expected:
                missing.append(name)
        return not missing, missing

    @staticmethod
    def _version_tuple(value: object) -> tuple[int, int, int]:
        match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", str(value or ""))
        return tuple(int(part) for part in match.groups()) if match else (0, 0, 0)

    @staticmethod
    def _payload(files: dict[str, bytes]) -> dict:
        return {
            name: {
                "content_base64": base64.b64encode(content).decode("ascii"),
                "sha256": hashlib.sha256(content).hexdigest(),
            }
            for name, content in files.items()
        }

    @staticmethod
    def _check_handler_api(domain: str, handler_key: str, expected_version: str) -> dict:
        if not handler_key:
            return {"status": "skipped", "message": "Ключ основного обработчика не задан; проверены наличие, SHA-256 и PHP-синтаксис."}
        if _key_domain(handler_key) != domain:
            raise ServerComponentsError("Домен ключа основного обработчика не совпадает с доменом сайта.")
        try:
            response = requests.post(
                f"https://{domain}/cloud-agent/handler.php",
                data={"dch_action": "handler_capabilities_v2"},
                headers={"X-API-Key": handler_key, "Accept": "application/json"},
                timeout=(12, 45),
            )
            data = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise ServerComponentsError(f"Не удалось проверить работу /cloud-agent/handler.php после установки: {exc}") from exc
        if response.status_code >= 400 or not isinstance(data, dict) or data.get("ok") is not True:
            message = str(data.get("message") if isinstance(data, dict) else "") or f"HTTP {response.status_code}"
            raise ServerComponentsError(f"Проверка /cloud-agent/handler.php не пройдена: {message}")
        actual = str((((data.get("capabilities") or {}).get("handler") or {}).get("version")) or "")
        if actual != expected_version:
            raise ServerComponentsError(
                f"/cloud-agent/handler.php отвечает с версией {actual or 'неизвестна'}, ожидалась {expected_version}."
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
                "message": (
                    "Не задан ключ DCH Updater. Для нового сайта создайте в корне папку "
                    "/cloud-agent/, загрузите в неё только файл updater.php из комплекта Cloud Agent, "
                    "откройте https://домен/cloud-agent/updater.php по HTTPS и сохраните показанный ключ."
                ),
            }
        client = None
        backup_id = ""
        changed = False
        changed_files: list[str] = []
        try:
            bundle = _load_bundle(self.bundle_root)
            domain = _key_domain(updater_key)
            if target.get("domain") and str(target["domain"]).strip().lower() != domain:
                raise ServerComponentsError("Домен ключа обновлятора не совпадает с настроенным сайтом.")
            if handler_key and _key_domain(handler_key) != domain:
                raise ServerComponentsError("Ключ основного обработчика относится к другому домену.")
            client = DchUpdaterClient(domain, updater_key, session=self.session_factory())

            # Prefer the new endpoint. A 404 means this is an older installation;
            # contact its root updater only for the one-time migration.
            try:
                current_status = client.call({"op": "status"})
            except ServerComponentsError as exc:
                if "HTTP 404" not in str(exc):
                    raise
                client.set_endpoint(OLD_UPDATER_ENDPOINT)
                current_status = client.call({"op": "status"})

            installed = current_status.get("files") if isinstance(current_status, dict) else {}
            if not isinstance(installed, dict):
                installed = {}

            # DCH Updater 1.0 used only three root files. Upgrade that updater
            # using its original protocol, then let its 1.1 code install the
            # six-file bridge package required for a safe transition.
            if not set(MIGRATION_FILES).issubset(installed):
                remote_updater_version = self._version_tuple(current_status.get("updater_version"))
                if remote_updater_version < (1, 1, 0):
                    legacy_matched, legacy_differences = self._files_match(
                        current_status, bundle, "legacy_files"
                    )
                    if not legacy_matched or remote_updater_version < (1, 1, 0):
                        client.call({
                            "op": "install",
                            "handler_version": bundle["handler_version"],
                            "updater_version": "1.1.0",
                            "files": self._payload(bundle["legacy_files"]),
                        })
                        changed = True
                        changed_files.extend(legacy_differences)
                    # The request replacing the updater still runs the old PHP
                    # code; status must be requested in a fresh HTTP request.
                    current_status = client.call({"op": "status"})
                    installed = current_status.get("files") if isinstance(current_status.get("files"), dict) else {}
                if not set(MIGRATION_FILES).issubset(installed):
                    if set(MANAGED_FILES).issubset(installed) and self._version_tuple(
                        current_status.get("updater_version")
                    ) >= (1, 2, 0):
                        pass
                    else:
                        raise ServerComponentsError(
                            "На сайте обнаружена неподдерживаемая версия DCH Updater. "
                            "Существующие файлы не удалены; проверьте, что старый /dch-updater.php доступен."
                        )

            # Migrate the old six-path release (v1.14) to the compact package.
            # The old updater installs the new v1.2 code and temporary bridges;
            # the new updater is then called directly from /cloud-agent/.
            if set(MIGRATION_FILES).issubset(installed) and self._version_tuple(
                current_status.get("updater_version")
            ) < (1, 2, 0):
                migration_matched, migration_differences = self._files_match(
                    current_status, bundle, "migration_files"
                )
                if not migration_matched:
                    migration_response = client.call({
                        "op": "install",
                        "handler_version": bundle["handler_version"],
                        "updater_version": bundle["updater_version"],
                        "files": self._payload(bundle["migration_files"]),
                    })
                    backup_id = str(migration_response.get("backup_id") or "")
                    changed = True
                    changed_files.extend(migration_differences or list(MIGRATION_FILES))
                client.set_endpoint(NEW_UPDATER_ENDPOINT)
                current_status = client.call({"op": "status"})
                installed = current_status.get("files") if isinstance(current_status.get("files"), dict) else {}

            if not set(MANAGED_FILES).issubset(installed):
                raise ServerComponentsError(
                    "Новый обновлятор не подтвердил три файла в /cloud-agent/. "
                    "Корневые совместимые файлы не удалялись."
                )

            matched, differences = self._files_match(current_status, bundle, "files")
            if not matched:
                install_response = client.call({
                    "op": "install",
                    "handler_version": bundle["handler_version"],
                    "updater_version": bundle["updater_version"],
                    "files": self._payload(bundle["files"]),
                })
                backup_id = str(install_response.get("backup_id") or backup_id)
                changed = True
                changed_files.extend(differences)
                current_status = client.call({"op": "status"})
                matched, differences = self._files_match(current_status, bundle, "files")
                if not matched:
                    raise ServerComponentsError(
                        "После установки контрольная проверка не пройдена: " + ", ".join(differences)
                    )

            api_check = self._check_handler_api(domain, handler_key, bundle["handler_version"])

            # Remove only the three exact compatibility shims created by the
            # previous release. Modified or unrelated root files are preserved.
            cleanup = client.call({"op": "prune_legacy_bridges"})
            removed = cleanup.get("removed") if isinstance(cleanup.get("removed"), list) else []
            preserved = cleanup.get("preserved") if isinstance(cleanup.get("preserved"), list) else []
            unique_changed_files = list(dict.fromkeys(changed_files + [f"removed:{item}" for item in removed]))
            message = (
                f"Установлены три PHP-файла Cloud Agent в /cloud-agent/ "
                f"(обработчик {bundle['handler_version']}, обновлятор {bundle['updater_version']})."
            )
            if preserved:
                message += " Корневые файлы с нестандартным содержимым оставлены без изменений: " + ", ".join(map(str, preserved)) + "."
            return {
                "id": stream_id, "name": name,
                "status": "updated" if changed or removed else "ok",
                "domain": domain,
                "handler_version": bundle["handler_version"],
                "updater_version": bundle["updater_version"],
                "api_check": api_check,
                "changed_files": unique_changed_files,
                "removed_bridges": removed,
                "preserved_root_files": preserved,
                "backup_id": backup_id,
                "files": current_status.get("files", {}),
                "message": message,
            }
        except Exception as exc:
            rollback_error = ""
            rollback_attempted = bool(changed and backup_id and client is not None)
            if rollback_attempted:
                try:
                    # A transition backup is created by v1.1 for six paths;
                    # v1.2 restores the three namespaced files from that backup.
                    client.set_endpoint(NEW_UPDATER_ENDPOINT)
                    client.call({"op": "rollback", "backup_id": backup_id})
                except Exception as rollback_exc:
                    rollback_error = str(rollback_exc)
                    logging.exception("DCH updater rollback failed for %s", target.get("domain") or stream_id)
            message = str(exc)
            if rollback_error:
                message += f"; автоматический откат тоже завершился ошибкой: {rollback_error}"
            elif rollback_attempted:
                message += "; предыдущая версия трёх файлов обработчика восстановлена."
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
