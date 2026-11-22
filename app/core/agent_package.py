from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath

from app.core.agents import (
    AGENT_ID_RE,
    normalize_agent_record,
    slugify_agent_id,
    validate_agent_public_text,
)
from app.core.secret_store import unprotect_secret


AGENT_PACKAGE_SCHEMA = "cloud-agent-agent-package/v1"
_MAX_ARCHIVE_BYTES = 120 * 1024 * 1024
_MAX_FILES = 2000
_MAX_TOTAL_BYTES = 120 * 1024 * 1024
_MAX_FILE_BYTES = 32 * 1024 * 1024
_MAX_MANIFEST_BYTES = 2 * 1024 * 1024
_BLOCKED_DIRS = {
    ".git", ".venv", "venv", "__pycache__", ".pytest_cache", "node_modules",
}
_BLOCKED_FILES = {
    "secrets.vault", "secrets.vault.key", "credentials.json", "secrets.json",
    "token.txt", "access_token.txt", "id_rsa", "id_ed25519",
}
_BLOCKED_SUFFIXES = {".key", ".token", ".pfx", ".p12", ".vault", ".secret", ".pem"}
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SECRET_ASSIGNMENT_RE = re.compile(
    rb"(?i)\\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|secret[_-]?key|password|passwd)\\b\\s*[:=]\\s*[\\\"']?([A-Za-z0-9_./+=-]{16,})"
)
_SECRET_TOKEN_RE = re.compile(
    rb"(?i)\\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,})\\b"
)
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


class AgentPackageError(ValueError):
    """An invalid or unsafe portable agent package."""


def _safe_relative_path(value: object) -> str:
    name = str(value or "")
    if not name or "\\" in name or "\x00" in name or len(name) > 220:
        raise AgentPackageError("В архиве обнаружено недопустимое имя файла.")
    windows = PureWindowsPath(name)
    path = PurePosixPath(name)
    if windows.is_absolute() or windows.drive or path.is_absolute():
        raise AgentPackageError(f"Абсолютный путь в архиве запрещён: {name}")
    if any(part in {"", ".", ".."} or part.endswith((" ", ".")) for part in path.parts):
        raise AgentPackageError(f"Небезопасный путь в архиве: {name}")
    for part in path.parts:
        if part.split(".", 1)[0].upper() in _WINDOWS_RESERVED or ":" in part:
            raise AgentPackageError(f"Недопустимое имя файла Windows: {name}")
    return path.as_posix()


def _blocked(relative: str) -> bool:
    path = PurePosixPath(relative)
    parts = [part.lower() for part in path.parts]
    filename = parts[-1]
    suffix = Path(filename).suffix.lower()
    return (
        any(part in _BLOCKED_DIRS for part in parts)
        or filename in _BLOCKED_FILES
        or filename.startswith(".env")
        or filename.startswith("secret")
        or filename.startswith("credential")
        or filename.endswith(("_token.txt", "_token.json", ".pem"))
        or suffix in _BLOCKED_SUFFIXES
        or filename.endswith((".pyc", ".pyo"))
    )


def _profile_for_export(record: dict) -> dict:
    normalized = normalize_agent_record(record)
    return {
        "id": normalized["id"],
        "name": normalized["name"],
        "role": normalized["role"],
        "description": normalized["description"],
        "instructions": normalized["instructions"],
        "enabled": normalized["enabled"],
        "secrets": [
            {
                "name": item["name"],
                "placeholder": item["placeholder"],
                "label": item["label"],
            }
            for item in normalized["secrets"]
        ],
    }


def _registered_secret_values(profile: dict) -> list[str]:
    values: list[str] = []
    for item in profile.get("secrets", []):
        reference = str(item.get("reference") or "")
        if reference:
            value = unprotect_secret(reference)
            if value:
                values.append(value)
    validate_agent_public_text(profile, values)
    return values


def _hash_file(path: Path, secret_values: list[str] | None = None) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    secrets_bytes = [
        value.encode("utf-8")
        for value in (secret_values or [])
        if isinstance(value, str) and len(value) >= 6
    ]
    with Path(path).open("rb") as stream:
        content = bytearray()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            size += len(chunk)
            if size > _MAX_FILE_BYTES:
                raise AgentPackageError(f"Файл слишком большой для переноса: {path.name}")
            digest.update(chunk)
            content.extend(chunk)
        if any(secret in content for secret in secrets_bytes):
            raise AgentPackageError(
                f"В локальном файле {path.name} обнаружено значение одного из сохранённых секретов. "
                "Удали ключ из исходного кода и используй context['secrets']."
            )
        if _SECRET_ASSIGNMENT_RE.search(content) or _SECRET_TOKEN_RE.search(content):
            raise AgentPackageError(
                f"В локальном файле {path.name} найдено поле или значение, похожее на встроенный ключ, токен или пароль. "
                "Перенеси секрет в таблицу локальных секретов и используй context['secrets']."
            )
    return size, digest.hexdigest()


def _collect_workspace_files(workspace: Path, secret_values: list[str]) -> list[dict]:
    root = Path(workspace)
    if root.is_symlink() or not root.is_dir():
        raise AgentPackageError("Локальная папка агента не найдена или является ссылкой.")
    files: list[dict] = []
    total = 0
    for current, dirs, filenames in os.walk(root, followlinks=False):
        current_path = Path(current)
        safe_dirs = []
        for directory in dirs:
            candidate = current_path / directory
            if candidate.is_symlink():
                raise AgentPackageError(f"Символическая ссылка в папке агента запрещена: {directory}")
            if directory.lower() not in _BLOCKED_DIRS:
                safe_dirs.append(directory)
        dirs[:] = safe_dirs
        for filename in filenames:
            candidate = current_path / filename
            if candidate.is_symlink():
                raise AgentPackageError(f"Символическая ссылка в папке агента запрещена: {filename}")
            if not candidate.is_file():
                continue
            relative = _safe_relative_path(candidate.relative_to(root).as_posix())
            if _blocked(relative):
                continue
            size, digest = _hash_file(candidate, secret_values)
            total += size
            if total > _MAX_TOTAL_BYTES:
                raise AgentPackageError("Общий размер файлов агента превышает 120 МБ.")
            files.append({"path": relative, "size_bytes": size, "sha256": digest})
            if len(files) > _MAX_FILES:
                raise AgentPackageError("В локальной папке агента слишком много файлов.")
    if not any(item["path"].lower() == "agent.py" for item in files):
        raise AgentPackageError("В папке агента отсутствует обязательный файл agent.py.")
    files.sort(key=lambda item: item["path"].casefold())
    return files


def export_agent_package(profile: dict, workspace: Path, destination: Path) -> Path:
    """Write a portable .cagent ZIP containing metadata and safe local workspace files."""
    safe_profile = _profile_for_export(profile)
    secret_values = _registered_secret_values(profile)
    files = _collect_workspace_files(Path(workspace), secret_values)
    manifest = {
        "schema": AGENT_PACKAGE_SCHEMA,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "agent": safe_profile,
        "files": files,
    }
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() and destination.is_dir():
        raise AgentPackageError("Вместо файла экспорта выбрана папка.")
    fd, temporary_name = tempfile.mkstemp(prefix=".agent-export-", suffix=".cagent", dir=destination.parent)
    os.close(fd)
    temporary = Path(temporary_name)
    try:
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            archive.writestr(
                "manifest.json",
                json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8"),
            )
            for entry in files:
                source = Path(workspace) / Path(*PurePosixPath(entry["path"]).parts)
                archive.write(source, f"workspace/{entry['path']}")
        if temporary.stat().st_size > _MAX_ARCHIVE_BYTES:
            raise AgentPackageError("Готовый пакет превышает допустимый размер 120 МБ.")
        os.replace(temporary, destination)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return destination


def inspect_agent_package(package_path: Path) -> dict:
    """Validate package metadata, archive paths, file sizes and SHA-256 hashes."""
    package_path = Path(package_path)
    if package_path.is_symlink() or not package_path.is_file():
        raise AgentPackageError("Файл пакета агента не найден или является ссылкой.")
    if package_path.stat().st_size <= 0 or package_path.stat().st_size > _MAX_ARCHIVE_BYTES:
        raise AgentPackageError("Размер пакета агента недопустим.")
    try:
        with zipfile.ZipFile(package_path, "r") as archive:
            infos = archive.infolist()
            if len(infos) > _MAX_FILES + 1:
                raise AgentPackageError("В пакете слишком много файлов.")
            entries: dict[str, zipfile.ZipInfo] = {}
            for info in infos:
                if info.is_dir():
                    continue
                name = _safe_relative_path(info.filename)
                folded = name.casefold()
                if folded in entries:
                    raise AgentPackageError(f"Повторяющийся путь в архиве: {name}")
                mode = (info.external_attr >> 16) & 0xFFFF
                if stat.S_ISLNK(mode):
                    raise AgentPackageError(f"Символическая ссылка в архиве запрещена: {name}")
                if mode and not (stat.S_ISREG(mode) or (mode & 0o170000) == 0):
                    raise AgentPackageError(f"Неподдерживаемый тип файла в архиве: {name}")
                entries[folded] = info

            manifest_info = entries.get("manifest.json")
            if manifest_info is None or manifest_info.file_size > _MAX_MANIFEST_BYTES:
                raise AgentPackageError("В пакете отсутствует корректный manifest.json.")
            try:
                document = json.loads(archive.read(manifest_info).decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise AgentPackageError("Манифест пакета агента повреждён.") from exc
            if not isinstance(document, dict) or document.get("schema") != AGENT_PACKAGE_SCHEMA:
                raise AgentPackageError("Формат пакета агента не поддерживается.")

            raw_agent = document.get("agent")
            if not isinstance(raw_agent, dict):
                raise AgentPackageError("В пакете отсутствует профиль агента.")
            secrets_doc = raw_agent.get("secrets", [])
            if not isinstance(secrets_doc, list) or len(secrets_doc) > 32:
                raise AgentPackageError("Список секретов в пакете повреждён.")
            safe_secrets = []
            for item in secrets_doc:
                if not isinstance(item, dict) or set(item) - {"name", "placeholder", "label"}:
                    raise AgentPackageError("Пакет содержит запрещённые поля секретов.")
                safe_secrets.append({
                    "name": item.get("name"),
                    "placeholder": item.get("placeholder"),
                    "label": item.get("label"),
                    "reference": "",
                })
            profile = normalize_agent_record({
                "id": raw_agent.get("id"),
                "name": raw_agent.get("name"),
                "role": raw_agent.get("role"),
                "description": raw_agent.get("description", ""),
                "instructions": raw_agent.get("instructions"),
                "enabled": raw_agent.get("enabled", True),
                "secrets": safe_secrets,
            })

            raw_files = document.get("files")
            if not isinstance(raw_files, list) or not raw_files or len(raw_files) > _MAX_FILES:
                raise AgentPackageError("Список файлов агента отсутствует или превышает лимит.")
            declared: dict[str, dict] = {}
            total = 0
            for item in raw_files:
                if not isinstance(item, dict):
                    raise AgentPackageError("Некорректная запись файла в манифесте.")
                relative = _safe_relative_path(item.get("path"))
                if _blocked(relative):
                    raise AgentPackageError(f"Пакет содержит запрещённый файл: {relative}")
                folded = relative.casefold()
                try:
                    size = int(item.get("size_bytes"))
                except (TypeError, ValueError, OverflowError) as exc:
                    raise AgentPackageError("Размер файла в манифесте задан неверно.") from exc
                digest = str(item.get("sha256") or "").lower()
                if size < 0 or size > _MAX_FILE_BYTES or not _SHA256_RE.fullmatch(digest):
                    raise AgentPackageError(f"Некорректные контрольные данные файла: {relative}")
                if folded in declared:
                    raise AgentPackageError(f"Повторяющийся файл в манифесте: {relative}")
                declared[folded] = {"path": relative, "size_bytes": size, "sha256": digest}
                total += size
                if total > _MAX_TOTAL_BYTES:
                    raise AgentPackageError("Общий размер файлов агента превышает 120 МБ.")

            archive_files = {
                name[len("workspace/"):].casefold(): info
                for name, info in entries.items()
                if name.startswith("workspace/")
            }
            expected_entries = {"manifest.json"} | {
                ("workspace/" + item["path"]).casefold()
                for item in declared.values()
            }
            if set(entries) != expected_entries:
                raise AgentPackageError("Пакет содержит файлы вне разрешённой структуры .cagent.")
            if set(archive_files) != set(declared):
                raise AgentPackageError("Состав файлов архива не совпадает с манифестом.")
            if "agent.py" not in declared:
                raise AgentPackageError("В пакете отсутствует обязательный файл agent.py.")

            for folded, item in declared.items():
                info = archive_files[folded]
                if info.file_size != item["size_bytes"]:
                    raise AgentPackageError(f"Размер файла не совпадает с манифестом: {item['path']}")
                digest = hashlib.sha256()
                received = 0
                with archive.open(info, "r") as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        received += len(chunk)
                        if received > _MAX_FILE_BYTES:
                            raise AgentPackageError(f"Файл превышает лимит: {item['path']}")
                        digest.update(chunk)
                if received != item["size_bytes"] or digest.hexdigest() != item["sha256"]:
                    raise AgentPackageError(f"Проверка целостности файла не пройдена: {item['path']}")
            return {
                "agent": profile,
                "files": [declared[key] for key in sorted(declared)],
                "file_count": len(declared),
                "total_bytes": total,
            }
    except zipfile.BadZipFile as exc:
        raise AgentPackageError("Файл не является корректным архивом агента.") from exc


def extract_agent_package(
    package_path: Path,
    agents_root: Path,
    *,
    agent_id: str | None = None,
    preserve_secret_refs: dict[str, str] | None = None,
) -> dict:
    """Install a validated package into a new local workspace without copying secrets."""
    details = inspect_agent_package(package_path)
    profile = details["agent"]
    target_id = str(agent_id or profile["id"]).strip().lower()
    if not AGENT_ID_RE.fullmatch(target_id):
        raise AgentPackageError("Для импорта задан недопустимый ID агента.")
    agents_root = Path(agents_root)
    if agents_root.is_symlink():
        raise AgentPackageError("Папка локальных агентов не может быть символической ссылкой.")
    agents_root.mkdir(parents=True, exist_ok=True)
    final_folder = agents_root / target_id
    if final_folder.exists() or final_folder.is_symlink():
        raise FileExistsError(f"Агент с ID {target_id} уже существует.")

    temp_root = Path(tempfile.mkdtemp(prefix=".agent-import-", dir=agents_root))
    staged_folder = temp_root / target_id
    staged_folder.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(package_path, "r") as archive:
            for item in details["files"]:
                relative = _safe_relative_path(item["path"])
                source_name = f"workspace/{relative}"
                destination = staged_folder.joinpath(*PurePosixPath(relative).parts)
                destination.parent.mkdir(parents=True, exist_ok=True)
                digest = hashlib.sha256()
                written = 0
                with archive.open(source_name, "r") as source, destination.open("xb") as output:
                    for chunk in iter(lambda: source.read(1024 * 1024), b""):
                        written += len(chunk)
                        if written > item["size_bytes"] or written > _MAX_FILE_BYTES:
                            raise AgentPackageError(f"Размер файла изменился во время импорта: {relative}")
                        digest.update(chunk)
                        output.write(chunk)
                if written != item["size_bytes"] or digest.hexdigest() != item["sha256"]:
                    raise AgentPackageError(f"Файл изменился во время импорта: {relative}")

        script = staged_folder / "agent.py"
        try:
            compile(script.read_text(encoding="utf-8-sig"), str(script), "exec")
        except (OSError, UnicodeError, SyntaxError) as exc:
            raise AgentPackageError(f"Локальный модуль agent.py не прошёл проверку: {exc}") from exc

        preserved = {str(key).upper(): str(value) for key, value in (preserve_secret_refs or {}).items()}
        imported_secrets = []
        for item in profile.get("secrets", []):
            imported_secrets.append({
                "name": item["name"],
                "placeholder": item["placeholder"],
                "label": item["label"],
                "reference": preserved.get(item["name"], ""),
            })
        profile["id"] = target_id
        profile["secrets"] = imported_secrets
        if any(not item["reference"] for item in imported_secrets):
            profile["enabled"] = False
        profile = normalize_agent_record(profile)
        os.replace(staged_folder, final_folder)
        return profile
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)
