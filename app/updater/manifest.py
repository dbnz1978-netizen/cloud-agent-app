from __future__ import annotations

import base64
import binascii
import json
import re
from copy import deepcopy
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .models import UpdateAsset, UpdateManifest

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_VERSION_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,180}$")
_REQUIRED_PACKAGES = {"python", "windows-x64", "updater"}


class ManifestError(ValueError):
    """Manifest is malformed, unsupported, or not signed by the pinned key."""


def _version_tuple(value: object) -> tuple[int, int, int]:
    text = str(value or "")
    match = _VERSION_RE.fullmatch(text)
    if not match:
        raise ManifestError("Версия должна иметь формат X.Y.Z без дополнительных суффиксов.")
    return tuple(int(part) for part in match.groups())


def canonical_manifest_payload(document: dict[str, Any]) -> bytes:
    """Canonical signing input: UTF-8 JSON sorted by key, excluding signature."""
    if not isinstance(document, dict):
        raise ManifestError("Манифест должен быть JSON-объектом.")
    unsigned = deepcopy(document)
    unsigned.pop("signature", None)
    try:
        return json.dumps(
            unsigned, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ManifestError("Манифест содержит неподдерживаемые значения.") from exc


def verify_manifest_signature(
    document: dict[str, Any],
    public_key_b64: str,
) -> None:
    if not public_key_b64:
        raise ManifestError("Публичный ключ подписи обновлений ещё не закреплён в приложении.")
    signature = document.get("signature")
    if not isinstance(signature, dict) or signature.get("algorithm") != "Ed25519":
        raise ManifestError("В манифесте отсутствует подпись Ed25519.")
    signature_b64 = signature.get("value")
    if not isinstance(signature_b64, str) or not signature_b64:
        raise ManifestError("Подпись манифеста пуста.")
    try:
        public_bytes = base64.b64decode(public_key_b64, validate=True)
        signature_bytes = base64.b64decode(signature_b64, validate=True)
        if len(public_bytes) != 32 or len(signature_bytes) != 64:
            raise ManifestError("Некорректная длина Ed25519 public key/signature.")
        public_key = Ed25519PublicKey.from_public_bytes(public_bytes)
        public_key.verify(signature_bytes, canonical_manifest_payload(document))
    except (ValueError, binascii.Error, InvalidSignature) as exc:
        raise ManifestError("Подпись манифеста недействительна. Установка отменена.") from exc


def parse_signed_manifest(
    document: dict[str, Any],
    public_key_b64: str,
) -> UpdateManifest:
    verify_manifest_signature(document, public_key_b64)

    if document.get("schema") != "cloud-agent-update-manifest/v1":
        raise ManifestError("Неподдерживаемая схема манифеста обновлений.")
    if document.get("product") != "CloudAgent":
        raise ManifestError("Манифест относится к другому продукту.")
    if document.get("channel") != "stable":
        raise ManifestError("Поддерживается только стабильный канал обновлений.")
    version = str(document.get("latest_version") or "")
    _version_tuple(version)

    minimum = str(document.get("minimum_updater_version") or "1.0.0")
    _version_tuple(minimum)
    published_at = str(document.get("published_at") or "")
    if not published_at or len(published_at) > 64:
        raise ManifestError("Не указана корректная дата публикации.")
    notes = str(document.get("release_notes") or "")
    release_url = str(document.get("release_url") or "")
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
        release_notes=notes,
        release_url=release_url,
        packages=packages,
        raw=document,
    )


def is_newer_version(latest: str, current: str) -> bool:
    return _version_tuple(latest) > _version_tuple(current)
