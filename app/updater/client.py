from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Callable

import requests

from .manifest import ManifestError, is_newer_version, parse_manifest
from .models import UpdateCheckResult, UpdateManifest
from . import settings


API_ROOT = "https://api.github.com"


class UpdateError(RuntimeError):
    """A safe, user-displayable update error."""


class UpdateClient:
    """Read-only client for the dedicated private app/release repository."""

    def __init__(
        self,
        token: str | None = None,
        repository: str = settings.UPDATE_REPOSITORY,
        branch: str = settings.UPDATE_BRANCH,
        timeout: tuple[int, int] = (settings.UPDATE_CONNECT_TIMEOUT, settings.UPDATE_READ_TIMEOUT),
    ):
        self.token = str(token or "").strip()
        self.repository = repository
        self.branch = branch
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "CloudAgent-Updater/1.0",
        })
        if self.token:
            self.session.headers["Authorization"] = f"Bearer {self.token}"

    def close(self) -> None:
        self.session.close()

    def validate_access(self) -> None:
        """Confirm that the supplied token can read the private update manifest."""
        if not self.token:
            raise UpdateError("Вставь отдельный Fine-grained token для обновлений.")

        url = f"{API_ROOT}/repos/{self.repository}/contents/{settings.UPDATE_MANIFEST_PATH}"
        try:
            response = self.session.get(
                url, params={"ref": self.branch}, timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise UpdateError(f"Не удалось связаться с источником обновлений. Проверь интернет-соединение.") from exc

        try:
            if response.status_code == 200:
                return
            if response.status_code == 401:
                raise UpdateError("Ключ доступа не принят. Проверь, не отозван ли он и не истёк ли срок действия.")
            if response.status_code == 403:
                raise UpdateError("Источник обновлений отказал в чтении. Проверь разрешение ключа на чтение.")
            if response.status_code == 404:
                raise UpdateError(
                    "Не найден файл обновлений или у ключа нет доступа к нему."
                )
            raise UpdateError(f"Источник обновлений вернул ошибку HTTP {response.status_code} при проверке ключа.")
        finally:
            response.close()

    def _require_ready(self) -> None:
        if not self.token:
            raise UpdateError(
                "Отдельный read-only токен обновлений ещё не настроен. "
                "Токен очереди заданий не используется и не передаётся этой подсистеме."
            )

    def fetch_manifest_document(self) -> dict:
        self._require_ready()
        url = f"{API_ROOT}/repos/{self.repository}/contents/{settings.UPDATE_MANIFEST_PATH}"
        try:
            response = self.session.get(
                url, params={"ref": self.branch}, timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise UpdateError(f"Не удалось подключиться к GitHub: {exc}") from exc
        if response.status_code == 404:
            raise UpdateError("Манифест обновлений пока не опубликован.")
        if response.status_code in (401, 403):
            raise UpdateError("Ключ доступа отклонён. Проверь его разрешение на получение обновлений.")
        if response.status_code >= 400:
            raise UpdateError(f"Источник обновлений вернул ошибку HTTP {response.status_code} при чтении описания версии.")
        try:
            item = response.json()
            if item.get("encoding") != "base64":
                raise ValueError("Неожиданный формат Contents API.")
            raw = base64.b64decode(item.get("content", ""), validate=False)
            document = json.loads(raw.decode("utf-8"))
            if not isinstance(document, dict):
                raise ValueError("Манифест должен быть JSON-объектом.")
            return document
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise UpdateError(f"Манифест обновлений повреждён: {exc}") from exc

    def check(self, current_version: str) -> UpdateCheckResult:
        document = self.fetch_manifest_document()
        try:
            manifest = parse_manifest(document)
            if is_newer_version(manifest.minimum_updater_version, settings.UPDATER_VERSION):
                raise UpdateError(
                    f"Для версии {manifest.version} требуется более новый компонент обновления "
                    f"(минимум {manifest.minimum_updater_version}). Установленная версия: {settings.UPDATER_VERSION}."
                )
            available = is_newer_version(manifest.version, current_version)
            required = available and is_newer_version(manifest.minimum_version, current_version)
        except ManifestError as exc:
            raise UpdateError(str(exc)) from exc
        return UpdateCheckResult(
            current_version=current_version,
            latest_version=manifest.version,
            update_available=available,
            update_required=required,
            manifest=manifest,
        )

    def download_asset(
        self,
        asset_id: int,
        filename: str,
        expected_size: int,
        expected_sha256: str,
        destination_dir: Path,
        progress: Callable[[int, int], None] | None = None,
    ) -> Path:
        self._require_ready()
        if int(asset_id) <= 0:
            raise UpdateError("Некорректный GitHub Release asset ID.")
        if int(expected_size) <= 0 or int(expected_size) > settings.MAX_UPDATE_ASSET_BYTES:
            raise UpdateError("Размер пакета обновления превышает допустимый предел.")
        if Path(filename).name != filename or ".." in filename:
            raise UpdateError("Небезопасное имя загружаемого файла.")

        url = f"{API_ROOT}/repos/{self.repository}/releases/assets/{int(asset_id)}"
        headers = {"Accept": "application/octet-stream"}
        try:
            response = self.session.get(
                url, headers=headers, stream=True, timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise UpdateError(f"Не удалось скачать пакет обновления: {exc}") from exc
        if response.status_code in (401, 403):
            response.close()
            raise UpdateError("У read-only токена нет доступа к Release assets.")
        if response.status_code >= 400:
            response.close()
            raise UpdateError(f"Источник обновлений вернул ошибку HTTP {response.status_code} при скачивании пакета.")

        destination_dir = Path(destination_dir)
        destination_dir.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=".download-", suffix=".part", dir=destination_dir)
        temp_path = Path(temp_name)
        digest = hashlib.sha256()
        received = 0
        try:
            if progress is not None:
                progress(0, int(expected_size))
            with os.fdopen(fd, "wb") as stream:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if not chunk:
                        continue
                    received += len(chunk)
                    if received > expected_size or received > settings.MAX_UPDATE_ASSET_BYTES:
                        raise UpdateError("Скачанный файл больше размера, указанного в манифесте.")
                    digest.update(chunk)
                    stream.write(chunk)
                    if progress is not None:
                        progress(received, int(expected_size))
                stream.flush()
                os.fsync(stream.fileno())
            if received != expected_size:
                raise UpdateError(f"Размер пакета не совпадает: ожидалось {expected_size}, получено {received}.")
            if digest.hexdigest() != expected_sha256.lower():
                raise UpdateError("SHA-256 пакета не совпадает с контрольной суммой манифеста.")
            final_path = destination_dir / filename
            os.replace(temp_path, final_path)
            return final_path
        except Exception:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        finally:
            response.close()
