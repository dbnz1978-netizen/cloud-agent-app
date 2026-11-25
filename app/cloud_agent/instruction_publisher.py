from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from app.core.secret_store import unprotect_secret
from app.updater.instructions import (
    INSTRUCTIONS_DIRECTORY,
    InstructionsSyncError,
    parse_instructions_manifest,
)
from .github_client import GitHubClient, GitHubError
from .streams import resolve_runtime_streams


INSTRUCTION_RETRY_BASE_MS = 15 * 60 * 1000
INSTRUCTION_RETRY_MAX_MS = 6 * 60 * 60 * 1000


def instruction_retry_delay_ms(attempt: int) -> int:
    """Return bounded exponential retry delay: 15m, 30m, 1h, up to 6h."""
    attempt = max(1, int(attempt))
    return min(INSTRUCTION_RETRY_BASE_MS * (2 ** min(attempt - 1, 5)), INSTRUCTION_RETRY_MAX_MS)


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".instruction-backup-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _load_instruction_bundle(instruction_dir: Path) -> tuple[str, dict, dict[str, bytes]]:
    root = Path(instruction_dir).resolve()
    manifest_path = root / "manifest.json"
    try:
        manifest_raw = manifest_path.read_bytes()
        manifest_document = json.loads(manifest_raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InstructionsSyncError(f"Не удалось прочитать локальный манифест инструкций: {exc}") from exc

    manifest = parse_instructions_manifest(manifest_document)
    files: dict[str, bytes] = {}
    for item in manifest.documents:
        path = root / item.filename
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise InstructionsSyncError(f"Не удалось прочитать инструкцию {item.filename}: {exc}") from exc
        if len(data) != item.size_bytes:
            raise InstructionsSyncError(f"Размер инструкции {item.filename} не совпадает с manifest.json.")
        if hashlib.sha256(data).hexdigest() != item.sha256:
            raise InstructionsSyncError(f"SHA-256 инструкции {item.filename} не совпадает с manifest.json.")
        files[f"{INSTRUCTIONS_DIRECTORY}/{item.filename}"] = data

    return manifest.version, manifest_document, files


def select_best_instruction_bundle(cache_root: Path, bundled_dir: Path) -> Path:
    """Choose the newest integrity-verified bundle between the update cache and app package.

    An older persisted cache must never shadow a newer instruction set shipped in
    the application update. Same-version divergence is treated as an integrity
    ambiguity and fails closed.
    """
    candidates: list[tuple[tuple[int, int, int], Path, dict]] = []
    state_path = Path(cache_root).resolve() / "state.json"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        relative = str(state.get("cache_relative_path") or "")
        cache_candidate = (Path(cache_root).resolve() / relative).resolve()
        cache_candidate.relative_to(Path(cache_root).resolve())
        candidate_paths = [cache_candidate, Path(bundled_dir).resolve()]
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        candidate_paths = [Path(bundled_dir).resolve()]

    for candidate in candidate_paths:
        try:
            version, manifest, _files = _load_instruction_bundle(candidate)
            version_tuple = tuple(int(part) for part in version.split("."))
            candidates.append((version_tuple, candidate, manifest))
        except (InstructionsSyncError, OSError, ValueError):
            continue

    if not candidates:
        raise InstructionsSyncError(
            "Нет локально проверенного комплекта инструкций ни в кэше, ни в пакете приложения."
        )

    newest = max(item[0] for item in candidates)
    latest = [item for item in candidates if item[0] == newest]
    if len(latest) > 1:
        canonical = json.dumps(latest[0][2], ensure_ascii=False, sort_keys=True)
        if any(json.dumps(item[2], ensure_ascii=False, sort_keys=True) != canonical for item in latest[1:]):
            raise InstructionsSyncError(
                "Найдены разные комплекты инструкций с одинаковой версией; публикация остановлена."
            )
    bundled = Path(bundled_dir).resolve()
    for _version, candidate, _manifest in latest:
        if candidate == bundled:
            return candidate
    return latest[0][1]


def _verify_remote_instruction_bundle(client: GitHubClient, files: dict[str, bytes]) -> int:
    """Verify every published instruction blob against the target branch after the commit."""
    _head_sha, remote_tree = client.get_recursive_tree()
    missing = sorted(path for path in files if path not in remote_tree)
    if missing:
        raise GitHubError(
            "GitHub не подтвердил наличие обязательных файлов инструкций после публикации: "
            + ", ".join(missing)
        )

    for path, expected in files.items():
        actual = client.read_bytes(path, max_bytes=2 * 1024 * 1024)
        if actual != expected:
            raise GitHubError(
                f"Содержимое {path} в рабочем репозитории не совпадает с проверенным комплектом."
            )
    return len(files)


def publish_instruction_bundle(
    client: GitHubClient,
    instruction_dir: Path,
    backup_root: Path,
) -> dict:
    """Publish only the verified ChatGPT instruction bundle to one working repository.

    Queue-owned files and runtime directories are never included in this write.
    Previous remote versions are backed up locally before the atomic Git commit.
    """
    version, source_manifest, document_files = _load_instruction_bundle(instruction_dir)
    target_manifest = dict(source_manifest)
    target_manifest["source_repository"] = client.repository
    target_manifest["source_branch"] = client.branch
    manifest_bytes = (json.dumps(target_manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    files = {
        **document_files,
        f"{INSTRUCTIONS_DIRECTORY}/manifest.json": manifest_bytes,
    }

    head_sha, tree = client.get_recursive_tree()
    manifest_path = f"{INSTRUCTIONS_DIRECTORY}/manifest.json"
    previous_manifest = None
    if manifest_path in tree:
        try:
            previous_manifest = json.loads(client.read_bytes(manifest_path, max_bytes=2 * 1024 * 1024).decode("utf-8"))
        except Exception as exc:
            raise GitHubError(
                "В репозитории уже есть каталог инструкций с неизвестным или повреждённым manifest.json. "
                "Файлы сохранены без изменений; проверь конфликт вручную."
            ) from exc
        if (
            not isinstance(previous_manifest, dict)
            or previous_manifest.get("schema") != "cloud-agent-instructions/v1"
            or str(previous_manifest.get("source_repository") or "").casefold() != client.repository.casefold()
            or str(previous_manifest.get("source_branch") or "").casefold() != client.branch.casefold()
        ):
            raise GitHubError(
                "В репозитории уже есть каталог инструкций, который не подтверждён как управляемый этим потоком. "
                "Cloud Agent не будет перезаписывать эти файлы."
            )
    previous_documents = {}
    if isinstance(previous_manifest, dict):
        for item in previous_manifest.get("documents", []):
            if isinstance(item, dict):
                relative = str(item.get("path") or item.get("filename") or "").strip()
                expected_hash = str(item.get("sha256") or "").lower()
                if relative and len(expected_hash) == 64:
                    previous_documents[f"{INSTRUCTIONS_DIRECTORY}/{relative}"] = expected_hash

    changed: dict[str, bytes] = {}
    old_versions: dict[str, bytes] = {}
    for path, data in files.items():
        if path not in tree:
            changed[path] = data
            continue
        old_data = client.read_bytes(path, max_bytes=2 * 1024 * 1024)
        # Existing instruction files may be upgraded only when a valid prior
        # Cloud Agent manifest proves ownership and the remote bytes still match it.
        # This check also applies when old and new bytes are identical: equality
        # does not prove ownership and must not silently adopt a user file.
        if path == manifest_path:
            if previous_manifest is None:
                raise GitHubError(
                    "Файл manifest.json уже существует и не принадлежит подтверждённой установке Cloud Agent. "
                    "Перезапись отменена."
                )
        else:
            old_hash = hashlib.sha256(old_data).hexdigest()
            if previous_documents.get(path) != old_hash:
                raise GitHubError(
                    f"Файл {path} уже существует или изменён пользователем. "
                    "Cloud Agent оставил его без изменений; разреши конфликт вручную."
                )
        if old_data == data:
            continue
        changed[path] = data
        old_versions[path] = old_data

    backup_files: list[str] = []
    if old_versions:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
        repo_key = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{client.repository}__{client.branch}")
        for relative, old_data in old_versions.items():
            backup_path = (
                Path(backup_root) / repo_key / "instructions_before_publish" / stamp / relative
            )
            _atomic_write(backup_path, old_data)
            backup_files.append(relative)

    commit = None
    if changed:
        commit = client.commit_tree_changes(
            changed,
            [],
            f"Cloud Agent: publish ChatGPT instructions v{version}",
            expected_head_sha=head_sha,
        )

    # Do not report readiness based only on a successful commit response. Read
    # the target branch again and compare every required byte with the verified
    # local bundle so ChatGPT cannot be given a repository that still returns 404.
    verified_files = _verify_remote_instruction_bundle(client, files)

    return {
        "repository": client.repository,
        "branch": client.branch,
        "instruction_version": version,
        "status": "published" if changed else "current",
        "verified": True,
        "verified_documents": len(document_files),
        "verified_files": verified_files,
        "expected_files": len(files),
        "manifest_verified": True,
        "written": sorted(changed),
        "backed_up": sorted(backup_files),
        "commit": commit.get("commit") if commit else None,
    }


def publish_instructions_to_streams(
    instruction_dir: Path,
    cloud_config: dict,
    backup_root: Path,
    stream_ids: list[str] | None = None,
) -> dict:
    """Publish the validated instruction bundle to every configured stream repository."""
    cloud = dict(cloud_config or {})
    primary_token = ""
    token_enc = str(cloud.get("token_enc") or "").strip()
    if token_enc:
        try:
            primary_token = unprotect_secret(token_enc).strip()
        except Exception:
            primary_token = ""

    # Validate the source bundle before opening any destination repository.
    source_version, _source_manifest, _source_files = _load_instruction_bundle(instruction_dir)
    streams = resolve_runtime_streams(cloud, primary_token)
    scope_all = stream_ids is None
    requested_ids = (
        {str(item).strip().lower() for item in stream_ids if str(item).strip()}
        if stream_ids is not None else {str(item.get("id") or "") for item in streams}
    )
    if not scope_all and not requested_ids:
        raise ValueError("Для адресной публикации нужно указать ID хотя бы одного потока.")
    target_streams = [item for item in streams if str(item.get("id") or "") in requested_ids]
    available_ids = {str(item.get("id") or "") for item in streams}
    results: list[dict] = [
        {
            "stream_id": missing_id, "repository": "", "branch": "",
            "status": "error", "verified": False,
            "error": "Выбранный поток не найден среди включённых и настроенных потоков.",
        }
        for missing_id in sorted(requested_ids - available_ids)
    ]
    seen: dict[tuple[str, str], dict] = {}

    for stream in target_streams:
        repository = str(stream.get("repository") or "").strip()
        requested_branch = str(stream.get("branch") or "").strip()
        stream_id = str(stream.get("id") or "unknown")
        token = str(stream.get("token") or "").strip()

        if stream.get("credential_error"):
            results.append({
                "stream_id": stream_id, "repository": repository,
                "branch": requested_branch, "status": "error",
                "verified": False, "error": str(stream["credential_error"]),
            })
            continue
        if not repository or not token:
            results.append({
                "stream_id": stream_id, "repository": repository,
                "branch": requested_branch, "status": "error", "verified": False,
                "error": "Для рабочего потока не настроен GitHub Token.",
            })
            continue

        client = None
        try:
            client = GitHubClient(token, repository, requested_branch or "main")
            identity = client.verify()
            if not identity.get("private") or not identity.get("can_write"):
                raise GitHubError("Для публикации инструкций нужен приватный репозиторий с Contents: Read and write.")
            branch = requested_branch or str(identity.get("default_branch") or "main")
            client.branch = branch
            key = (repository.casefold(), branch)
            if key in seen:
                previous = seen[key]
                if previous.get("verified"):
                    results.append({
                        "stream_id": stream_id, "repository": repository, "branch": branch,
                        "instruction_version": source_version, "status": "current",
                        "verified": True,
                        "verified_documents": previous.get("verified_documents", 0),
                        "verified_files": previous.get("verified_files", 0),
                        "expected_files": previous.get("expected_files", previous.get("verified_files", 0)),
                        "manifest_verified": previous.get("manifest_verified", False),
                        "written": [], "backed_up": [], "commit": previous.get("commit"),
                        "shared_with_stream_id": previous.get("stream_id"),
                    })
                else:
                    results.append({
                        "stream_id": stream_id, "repository": repository, "branch": branch,
                        "status": "error", "verified": False,
                        "error": "Инструкции для общей пары репозиторий/ветка не были подтверждены первым потоком.",
                    })
                continue
            result = publish_instruction_bundle(client, instruction_dir, backup_root)
            result["stream_id"] = stream_id
            seen[key] = result
            results.append(result)
        except Exception as exc:
            results.append({
                "stream_id": stream_id, "repository": repository,
                "branch": client.branch if client is not None else requested_branch,
                "status": "error", "error": f"{type(exc).__name__}: {exc}",
            })
        finally:
            if client is not None:
                client.close()

    return {
        "instruction_version": source_version,
        "total": len(results),
        "results": results,
        "scope_all": scope_all,
        "requested_stream_ids": sorted(requested_ids),
        "published": sum(bool(item.get("verified")) for item in results),
        "failed": sum(not bool(item.get("verified")) for item in results),
    }
