from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import requests

from . import settings


INSTRUCTIONS_REPOSITORY = settings.UPDATE_REPOSITORY
INSTRUCTIONS_BRANCH = settings.UPDATE_BRANCH
INSTRUCTIONS_DIRECTORY = "bootstrap/package/CHATGPT_INSTRUCTIONS"
INSTRUCTIONS_MANIFEST_PATH = f"{INSTRUCTIONS_DIRECTORY}/manifest.json"
INSTRUCTIONS_SCHEMA = "cloud-agent-instructions/v1"
MAX_MANIFEST_BYTES = 256 * 1024
MAX_DOCUMENT_BYTES = 2 * 1024 * 1024
MAX_TOTAL_DOCUMENT_BYTES = 16 * 1024 * 1024
MAX_DOCUMENTS = 16
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_VERSION_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
_FILENAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,120}\.md$")
_LEGACY_REQUIRED_DOCUMENTS = {
    "CHATGPT_CLOUD_AGENT_PROMPT_RU.md",
    "CLOUD_AGENT_PROTOCOL_RU.md",
    "DB_SAFE_OPERATIONS_RU.md",
    "LARGE_BACKUP_WORKFLOW_RU.md",
    "SANDBOX_CAPABILITIES_RU.md",
    "SECURITY_RULES_RU.md",
    "SITE_PROJECT_CONTEXT_RU.md",
    "START_HERE.md",
}
_CURRENT_REQUIRED_DOCUMENTS = _LEGACY_REQUIRED_DOCUMENTS | {
    "CATALOG_AI_WORKFLOW_RU.md",
}
_SUPPORTED_REQUIRED_DOCUMENT_SETS = (
    _LEGACY_REQUIRED_DOCUMENTS,
    _CURRENT_REQUIRED_DOCUMENTS,
)


class InstructionsSyncError(RuntimeError):
    """A safe, user-displayable instruction download error."""


@dataclass(frozen=True)
class InstructionDocument:
    filename: str
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class InstructionManifest:
    version: str
    published_at: str
    documents: tuple[InstructionDocument, ...]
    raw: dict


def parse_instructions_manifest(document: object) -> InstructionManifest:
    if not isinstance(document, dict):
        raise InstructionsSyncError("Манифест инструкций должен быть JSON-объектом.")
    if document.get("schema") != INSTRUCTIONS_SCHEMA:
        raise InstructionsSyncError("Неподдерживаемая схема манифеста инструкций.")
    if document.get("source_repository") != INSTRUCTIONS_REPOSITORY:
        raise InstructionsSyncError("Манифест указывает на неизвестный репозиторий инструкций.")
    if document.get("source_branch") != INSTRUCTIONS_BRANCH:
        raise InstructionsSyncError("Манифест указывает на неизвестную ветку инструкций.")
    version = str(document.get("instruction_version") or "")
    if not _VERSION_RE.fullmatch(version):
        raise InstructionsSyncError("Версия инструкций должна иметь формат X.Y.Z.")
    published_at = str(document.get("published_at") or "")
    if not published_at or len(published_at) > 64:
        raise InstructionsSyncError("В манифесте не указана дата публикации.")

    raw_documents = document.get("documents")
    if not isinstance(raw_documents, list) or not 1 <= len(raw_documents) <= MAX_DOCUMENTS:
        raise InstructionsSyncError("В манифесте указан недопустимый список документов.")

    parsed: list[InstructionDocument] = []
    seen: set[str] = set()
    total_size = 0
    for item in raw_documents:
        if not isinstance(item, dict):
            raise InstructionsSyncError("Описание одного из документов повреждено.")
        filename = str(item.get("path") or "")
        if not _FILENAME_RE.fullmatch(filename) or Path(filename).name != filename:
            raise InstructionsSyncError("Манифест содержит небезопасный путь к документу.")
        if filename in seen:
            raise InstructionsSyncError(f"Документ повторяется в манифесте: {filename}")
        seen.add(filename)
        try:
            size_bytes = int(item.get("size_bytes"))
        except (TypeError, ValueError, OverflowError) as exc:
            raise InstructionsSyncError(f"Некорректный размер документа {filename}.") from exc
        digest = str(item.get("sha256") or "").lower()
        if size_bytes <= 0 or size_bytes > MAX_DOCUMENT_BYTES:
            raise InstructionsSyncError(f"Недопустимый размер документа {filename}.")
        if not _SHA256_RE.fullmatch(digest):
            raise InstructionsSyncError(f"Некорректная SHA-256 сумма документа {filename}.")
        total_size += size_bytes
        if total_size > MAX_TOTAL_DOCUMENT_BYTES:
            raise InstructionsSyncError("Общий размер инструкций превышает допустимый предел.")
        parsed.append(InstructionDocument(filename, size_bytes, digest))

    if not any(seen == required for required in _SUPPORTED_REQUIRED_DOCUMENT_SETS):
        required = min(
            _SUPPORTED_REQUIRED_DOCUMENT_SETS,
            key=lambda candidate: len(candidate - seen) + len(seen - candidate),
        )
        missing = sorted(required - seen)
        extra = sorted(seen - required)
        details = []
        if missing:
            details.append("отсутствуют: " + ", ".join(missing))
        if extra:
            details.append("неизвестные: " + ", ".join(extra))
        raise InstructionsSyncError("Комплект инструкций неполон (" + "; ".join(details) + ").")

    parsed.sort(key=lambda item: item.filename)
    return InstructionManifest(version, published_at, tuple(parsed), document)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _fetch_contents_bytes(session: requests.Session, path: str) -> bytes:
    url = (
        f"https://api.github.com/repos/{INSTRUCTIONS_REPOSITORY}/contents/"
        f"{quote(path, safe='/')}"
    )
    try:
        response = session.get(
            url,
            params={"ref": INSTRUCTIONS_BRANCH},
            timeout=(settings.UPDATE_CONNECT_TIMEOUT, settings.UPDATE_READ_TIMEOUT),
        )
    except requests.RequestException as exc:
        raise InstructionsSyncError(f"Не удалось подключиться к GitHub для получения инструкций: {exc}") from exc

    try:
        if response.status_code == 401:
            raise InstructionsSyncError("GitHub не принял токен обновлений. Проверь, не отозван ли он и не истёк ли срок.")
        if response.status_code == 403:
            raise InstructionsSyncError("Нет права Contents: Read-only к приватному cloud-agent-app или GitHub временно ограничил запросы.")
        if response.status_code == 404:
            raise InstructionsSyncError(f"GitHub не нашёл файл инструкций: {path}.")
        if response.status_code != 200:
            raise InstructionsSyncError(f"GitHub вернул HTTP {response.status_code} при загрузке инструкций.")
        try:
            item = response.json()
            if not isinstance(item, dict) or item.get("encoding") != "base64":
                raise ValueError("неожиданный формат Contents API")
            encoded = re.sub(r"\s+", "", str(item.get("content") or ""))
            raw = base64.b64decode(encoded, validate=True)
        except (ValueError, TypeError) as exc:
            raise InstructionsSyncError(f"GitHub вернул повреждённый файл {path}: {exc}") from exc
        return raw
    finally:
        response.close()


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".instructions-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def get_instruction_cache_status(cache_root: Path) -> dict | None:
    root = Path(cache_root).resolve()
    state_path = root / "state.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(state, dict) or state.get("schema") != "cloud-agent-instruction-cache/v1":
            return None
        relative = Path(str(state.get("cache_relative_path") or ""))
        if relative.is_absolute() or ".." in relative.parts:
            return None
        cache_dir = (root / relative).resolve()
        cache_dir.relative_to(root)
        if not cache_dir.is_dir():
            return None
        state["cache_path"] = str(cache_dir)
        return state
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None


def _local_cache_matches(cache_dir: Path, manifest: InstructionManifest) -> bool:
    for document in manifest.documents:
        path = cache_dir / document.filename
        try:
            data = path.read_bytes()
        except OSError:
            return False
        if len(data) != document.size_bytes or hashlib.sha256(data).hexdigest() != document.sha256:
            return False
    return True


def sync_instruction_cache(token: str, cache_root: Path) -> dict:
    token = str(token or "").strip()
    if not token:
        raise InstructionsSyncError("Не настроен отдельный read-only токен обновлений.")

    cache_root = Path(cache_root).resolve()
    versions_root = cache_root / "versions"
    versions_root.mkdir(parents=True, exist_ok=True)

    session = requests.Session()
    session.headers.update({
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "CloudAgent-Instructions/1.0",
        "Authorization": f"Bearer {token}",
    })
    try:
        manifest_raw = _fetch_contents_bytes(session, INSTRUCTIONS_MANIFEST_PATH)
        if len(manifest_raw) > MAX_MANIFEST_BYTES:
            raise InstructionsSyncError("Манифест инструкций превышает допустимый размер.")
        manifest_hash = hashlib.sha256(manifest_raw).hexdigest()
        try:
            manifest_document = json.loads(manifest_raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise InstructionsSyncError(f"Манифест инструкций повреждён: {exc}") from exc
        manifest = parse_instructions_manifest(manifest_document)

        current = get_instruction_cache_status(cache_root)
        if (
            current
            and current.get("manifest_sha256") == manifest_hash
            and _local_cache_matches(Path(current["cache_path"]), manifest)
        ):
            checked_at = _utc_now()
            state = {key: value for key, value in current.items() if key != "cache_path"}
            state["last_checked_at"] = checked_at
            _write_atomic(
                cache_root / "state.json",
                json.dumps(state, ensure_ascii=False, indent=2).encode("utf-8"),
            )
            return {
                "updated": False,
                "instruction_version": manifest.version,
                "files_count": len(manifest.documents),
                "manifest_sha256": manifest_hash,
                "checked_at": checked_at,
                "cache_path": str(current["cache_path"]),
            }

        stage_dir = Path(tempfile.mkdtemp(prefix=".instructions-stage-", dir=versions_root))
        try:
            total_written = 0
            for document in manifest.documents:
                path = f"{INSTRUCTIONS_DIRECTORY}/{document.filename}"
                data = _fetch_contents_bytes(session, path)
                if len(data) != document.size_bytes:
                    raise InstructionsSyncError(
                        f"Размер {document.filename} не совпадает с манифестом: "
                        f"ожидалось {document.size_bytes}, получено {len(data)}."
                    )
                digest = hashlib.sha256(data).hexdigest()
                if digest != document.sha256:
                    raise InstructionsSyncError(f"SHA-256 документа {document.filename} не совпадает с манифестом.")
                total_written += len(data)
                if total_written > MAX_TOTAL_DOCUMENT_BYTES:
                    raise InstructionsSyncError("Скачанный комплект инструкций превысил допустимый размер.")
                (stage_dir / document.filename).write_bytes(data)

            (stage_dir / "manifest.json").write_bytes(manifest_raw)
            folder_name = f"v{manifest.version}-{manifest_hash[:12]}"
            final_dir = versions_root / folder_name
            if final_dir.exists():
                if not _local_cache_matches(final_dir, manifest):
                    final_dir = versions_root / f"{folder_name}-{uuid.uuid4().hex[:8]}"
                else:
                    shutil.rmtree(stage_dir, ignore_errors=True)
                    stage_dir = None
            if stage_dir is not None:
                os.replace(stage_dir, final_dir)
                stage_dir = None

            checked_at = _utc_now()
            cache_relative = final_dir.relative_to(cache_root).as_posix()
            state = {
                "schema": "cloud-agent-instruction-cache/v1",
                "instruction_version": manifest.version,
                "manifest_sha256": manifest_hash,
                "published_at": manifest.published_at,
                "last_checked_at": checked_at,
                "cache_relative_path": cache_relative,
                "documents": [item.filename for item in manifest.documents],
            }
            _write_atomic(
                cache_root / "state.json",
                json.dumps(state, ensure_ascii=False, indent=2).encode("utf-8"),
            )
            return {
                "updated": True,
                "instruction_version": manifest.version,
                "files_count": len(manifest.documents),
                "manifest_sha256": manifest_hash,
                "checked_at": checked_at,
                "cache_path": str(final_dir),
            }
        finally:
            if stage_dir is not None:
                shutil.rmtree(stage_dir, ignore_errors=True)
    finally:
        session.close()
