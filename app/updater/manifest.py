from __future__ import annotations

import re
from typing import Any

from .models import UpdateAsset, UpdateManifest

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_VERSION_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,180}$")
_REQUIRED_PACKAGES = {"python", "windows-x64", "updater"}


class ManifestError(ValueError):
    """Manifest is malformed or unsupported."""


def _version_tuple(value: object) -> tuple[int, int, int]:
    text = str(value or "")
    match = _VERSION_RE.fullmatch(text)
    if not match:
        raise ManifestError("Версия должна иметь формат X.Y.Z без дополнительных суффиксов.")
    return tuple(int(part) for part in match.groups())


def sanitize_release_notes(value: object) -> str:
    """Hide repository identities, pull-request attribution and source links."""
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    cleaned: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            if cleaned and cleaned[-1] != "":
                cleaned.append("")
            continue
        lowered = line.lower()
        if "github.com/" in lowered or "githubusercontent.com" in lowered:
            continue
        if re.search(r"\bby\s+@[a-z0-9-]+", lowered):
            continue
        line = re.sub(r"@[a-zA-Z0-9-]+", "", line)
        line = re.sub(r"\[[^\]]*\]\((?:https?://|www\.)[^)]*\)", "", line)
        line = re.sub(r"https?://\S+", "", line)
        line = re.sub(r"\s{2,}", " ", line).strip(" -|")
        if line.lower().startswith(("full changelog", "полный список изменений")):
            continue
        if line:
            cleaned.append(line)
    while cleaned and not cleaned[-1]:
        cleaned.pop()
    return "\n".join(cleaned)


def parse_manifest(document: dict[str, Any]) -> UpdateManifest:
    """Parse the update manifest retrieved from the token-authenticated private repo."""
    if not isinstance(document, dict):
        raise ManifestError("Манифест должен быть JSON-объектом.")
    if document.get("schema") != "cloud-agent-update-manifest/v2":
        raise ManifestError("Неподдерживаемая схема манифеста обновлений.")
    if document.get("status") == "not_published":
        raise ManifestError("Манифест обновлений ещё не опубликован. Сначала опубликуй стабильный GitHub Release.")
    if document.get("product") != "CloudAgent":
        raise ManifestError("Манифест относится к другому продукту.")
    if document.get("channel") != "stable":
        raise ManifestError("Поддерживается только стабильный канал обновлений.")

    version = str(document.get("latest_version") or "")
    _version_tuple(version)
    minimum = str(document.get("minimum_updater_version") or "1.0.0")
    _version_tuple(minimum)
    minimum_version = str(document.get("minimum_version") or version)
    if _version_tuple(minimum_version) > _version_tuple(version):
        raise ManifestError("Минимальная допустимая версия не может быть новее последней версии.")

    published_at = str(document.get("published_at") or "")
    if not published_at or len(published_at) > 64:
        raise ManifestError("Не указана корректная дата публикации.")
    notes = sanitize_release_notes(document.get("release_notes"))
    release_url = ""  # Do not expose the private release source in the user interface.
    if len(notes) > 20_000 or len(release_url) > 500:
        raise ManifestError("Слишком большой журнал изменений или URL релиза.")

    packages_doc = document.get("packages")
    if not isinstance(packages_doc, dict) or set(packages_doc) != _REQUIRED_PACKAGES:
        raise ManifestError("Нужны три пакета: python, windows-x64 и updater.")

    packages: dict[str, UpdateAsset] = {}
    for kind in sorted(_REQUIRED_PACKAGES):
        item = packages_doc.get(kind)
        if not isinstance(item, dict):
            raise ManifestError(f"Описание пакета {kind} повреждено.")
        try:
            asset_id = int(item.get("asset_id"))
            size_bytes = int(item.get("size_bytes"))
        except (TypeError, ValueError, OverflowError) as exc:
            raise ManifestError(f"Некорректный asset_id/size_bytes для {kind}.") from exc

        filename = str(item.get("filename") or "")
        digest = str(item.get("sha256") or "").lower()
        if asset_id <= 0 or size_bytes <= 0 or size_bytes > 512 * 1024 * 1024:
            raise ManifestError(f"Недопустимый размер или ID GitHub asset для {kind}.")
        if not _FILENAME_RE.fullmatch(filename) or ".." in filename or "/" in filename or "\\" in filename:
            raise ManifestError(f"Недопустимое имя файла пакета {kind}.")
        if not _SHA256_RE.fullmatch(digest):
            raise ManifestError(f"Некорректная SHA-256 контрольная сумма для {kind}.")
        packages[kind] = UpdateAsset(kind, asset_id, filename, size_bytes, digest)

    return UpdateManifest(
        version=version,
        channel="stable",
        published_at=published_at,
        minimum_updater_version=minimum,
        minimum_version=minimum_version,
        release_notes=notes,
        release_url=release_url,
        packages=packages,
        raw=document,
    )


def is_newer_version(latest: str, current: str) -> bool:
    return _version_tuple(latest) > _version_tuple(current)
