from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from app.core.paths import APP_ROOT
from .github_client import GitHubClient, GitHubError

MANIFEST_PATH = ".cloudagent/manifest.json"
MANIFEST_SCHEMA = "cloud-agent-manifest/v1"
PACKAGE_NAME = "CloudAgent"
MAX_PACKAGE_FILES = 250
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_PACKAGE_BYTES = 100 * 1024 * 1024
PROTECTED_RUNTIME_REPOSITORIES = frozenset({"dbnz1978-netizen/chatgpt-cloud-agent"})


def is_protected_runtime_repository(repository: str) -> bool:
    """Return whether a repository is reserved for Cloud Agent queue transport/results."""
    normalized = str(repository or "").strip().casefold()
    return normalized in PROTECTED_RUNTIME_REPOSITORIES


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _safe_relative(path: str) -> str:
    value = str(path or "").replace("\\", "/")
    parts = PurePosixPath(value).parts
    if not value or value.startswith("/") or any(part in {"", ".", ".."} for part in parts):
        raise ValueError(f"Unsafe package path: {path!r}")
    if parts[0].casefold() == ".cloudagent":
        raise ValueError("The .cloudagent directory is reserved for synchronization metadata")
    reserved = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
    for part in parts:
        if any(ch in part for ch in '<>:"|?*') or any(ord(ch) < 32 for ch in part):
            raise ValueError(f"Unsafe package path: {path!r}")
        if part.endswith((" ", ".")) or part.split(".", 1)[0].upper() in reserved:
            raise ValueError(f"Unsafe Windows file name in package path: {path!r}")
    if any("\x00" in part for part in parts):
        raise ValueError(f"Unsafe package path: {path!r}")
    return "/".join(parts)


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".cloud-agent-sync-", suffix=".tmp", dir=str(path.parent))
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


@dataclass
class SyncPlan:
    repository: str
    branch: str
    head_sha: str
    package_version: str
    writes: dict[str, bytes] = field(default_factory=dict)
    deletes: list[str] = field(default_factory=list)
    pending_deletes: list[str] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    adopted: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    managed_files: dict[str, str] = field(default_factory=dict)
    ignored_files: dict[str, dict[str, str | None]] = field(default_factory=dict)
    remote_data: dict[str, bytes] = field(default_factory=dict)
    local_data: dict[str, bytes] = field(default_factory=dict)
    backup_remote_paths: list[str] = field(default_factory=list)
    manifest_exists: bool = False
    manifest_sha: str = ""
    manifest_old: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    @property
    def additions(self) -> list[str]:
        return [path for path in self.writes if path not in self.remote_data]

    @property
    def updates(self) -> list[str]:
        return [path for path in self.writes if path in self.remote_data]

    def summary(self) -> dict[str, Any]:
        return {
            "repository": self.repository,
            "branch": self.branch,
            "additions": len(self.additions),
            "updates": len(self.updates),
            "pending_deletions": len(self.pending_deletes),
            "conflicts": len(self.conflicts),
            "adopted": len(self.adopted),
            "unchanged": len(self.unchanged),
            "errors": list(self.errors),
            "addition_paths": sorted(self.additions),
            "update_paths": sorted(self.updates),
            "deletion_paths": sorted(self.pending_deletes),
            "conflict_paths": [item["path"] for item in self.conflicts],
        }



def sync_workspace_to_streams(
    cloud_config: dict, primary_token: str, package_root: Path, backup_root: Path,
) -> dict[str, Any]:
    """Synchronize the managed bootstrap workspace to every non-runtime stream.

    Existing queue files are protected by RepositorySynchronizer's three-way
    manifest; user edits become conflicts, obsolete files are retained, and
    the runtime queue repository is deliberately excluded.
    """
    from app.cloud_agent.repository_locks import repository_write_lock
    from app.cloud_agent.streams import resolve_runtime_streams

    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    streams = resolve_runtime_streams(cloud_config, primary_token)
    for stream in streams:
        repository = str(stream.get("repository") or "").strip()
        branch = str(stream.get("branch") or "").strip()
        if not repository or is_protected_runtime_repository(repository):
            continue
        key = f"{repository.casefold()}@{branch.casefold()}"
        if key in seen:
            continue
        seen.add(key)
        client = None
        try:
            if stream.get("credential_error"):
                raise GitHubError(str(stream["credential_error"]))
            token = str(stream.get("token") or "").strip()
            if not token:
                raise GitHubError("No GitHub token is configured for this stream")
            client = GitHubClient(token, repository, branch or "main")
            identity = client.verify()
            if identity.get("private") is not True:
                raise GitHubError("Workspace repositories must be private")
            if not identity.get("can_write"):
                raise GitHubError("The stream token needs Contents: Read and write")
            if not branch:
                client.branch = str(identity.get("default_branch") or "main")
            synchronizer = RepositorySynchronizer(client, package_root, backup_root)
            with repository_write_lock(repository, client.branch):
                plan = synchronizer.preview()
                applied = synchronizer.apply(plan, allow_deletes=False)
            conflicts = list(applied.get("unresolved_conflicts") or [])
            results.append({
                "repository": repository, "branch": client.branch,
                "status": "conflicts" if conflicts else ("published" if applied.get("commit") else "current"),
                "written": list(applied.get("written") or []),
                "backed_up": list(applied.get("backed_up_remote") or []),
                "conflicts": conflicts,
                "pending_deletions": list(applied.get("pending_deletions") or []),
                "commit": applied.get("commit"),
            })
        except Exception as exc:
            results.append({
                "repository": repository, "branch": branch,
                "status": "error", "error": f"{type(exc).__name__}: {exc}",
            })
        finally:
            if client is not None:
                client.close()
    return {
        "total": len(results),
        "published": sum(1 for item in results if item["status"] in {"published", "current"}),
        "failed": sum(1 for item in results if item["status"] == "error"),
        "conflicts": sum(1 for item in results if item["status"] == "conflicts"),
        "results": results,
    }


class RepositorySynchronizer:
    """Three-way synchronizer for the local bootstrap package and one GitHub repo.

    The repo manifest stores the last mutually agreed SHA-256 for every managed
    file. Local and remote edits are compared to that baseline. Divergent edits
    become explicit conflicts; nothing is silently overwritten.
    """

    def __init__(
        self,
        github: GitHubClient,
        package_root: Path,
        backup_root: Path | None = None,
        on_progress: Callable[[str, int, int, str], None] | None = None,
    ):
        self.github = github
        self.package_root = Path(package_root).resolve()
        self.backup_root = Path(backup_root or (APP_ROOT / "bootstrap" / "sync_backups")).resolve()
        self.on_progress = on_progress or (lambda _phase, _current, _total, _detail: None)

    def _report_progress(self, phase: str, current: int, total: int, detail: str = "") -> None:
        try:
            self.on_progress(str(phase), max(0, int(current)), max(0, int(total)), str(detail))
        except Exception:
            # Progress reporting must never break repository synchronization.
            pass

    def _assert_sync_allowed(self) -> None:
        if is_protected_runtime_repository(self.github.repository):
            raise GitHubError(
                "Prompt/package synchronization is disabled for the protected Cloud Agent runtime queue repository. "
                "The repository is reserved for job transport and results; use the application release to update prompts."
            )

    def _load_package(self) -> tuple[dict[str, bytes], str]:
        if not self.package_root.is_dir():
            raise FileNotFoundError(f"Bootstrap package folder is missing: {self.package_root}")
        files: dict[str, bytes] = {}
        total = 0
        for current, dirnames, filenames in os.walk(self.package_root, followlinks=False):
            base = Path(current)
            safe_dirs = []
            for name in dirnames:
                folder = base / name
                if folder.is_symlink() or getattr(folder, "is_junction", lambda: False)():
                    raise ValueError(f"Bootstrap package contains a linked directory: {folder}")
                safe_dirs.append(name)
            dirnames[:] = safe_dirs
            for name in sorted(filenames, key=str.casefold):
                source = base / name
                if source.is_symlink():
                    raise ValueError(f"Bootstrap package contains a symbolic link: {source}")
                relative = _safe_relative(source.relative_to(self.package_root).as_posix())
                # ChatGPT instructions are exclusively managed by the dedicated
                # workspace publisher, never by the general bootstrap sync.
                if relative.casefold().startswith("chatgpt_instructions/"):
                    continue
                data = source.read_bytes()
                if len(data) > MAX_FILE_BYTES:
                    raise ValueError(f"Bootstrap file exceeds 50 MiB: {relative}")
                total += len(data)
                if total > MAX_PACKAGE_BYTES:
                    raise ValueError("Bootstrap package exceeds 100 MiB in total")
                files[relative] = data
                if len(files) > MAX_PACKAGE_FILES:
                    raise ValueError(f"Bootstrap package exceeds {MAX_PACKAGE_FILES} files")
        version = "1.0.0"
        package_meta = files.get("package.json")
        if package_meta:
            try:
                parsed = json.loads(package_meta.decode("utf-8"))
                version = str(parsed.get("version") or version)
            except (UnicodeDecodeError, ValueError, AttributeError):
                raise ValueError("bootstrap/package.json is invalid JSON")
        return files, version

    def _remote_manifest(self, tree: dict[str, dict]) -> tuple[dict[str, Any], str, bool]:
        entry = tree.get(MANIFEST_PATH)
        if not entry:
            return {"schema": MANIFEST_SCHEMA, "managed_files": {}}, "", False
        raw = self.github.read_bytes(MANIFEST_PATH, max_bytes=2 * 1024 * 1024)
        try:
            manifest = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise GitHubError("Repository .cloudagent/manifest.json is not valid UTF-8 JSON") from exc
        if not isinstance(manifest, dict) or manifest.get("schema") != MANIFEST_SCHEMA:
            raise GitHubError("Unsupported or invalid .cloudagent/manifest.json schema; refusing to overwrite it")
        managed = manifest.get("managed_files")
        if not isinstance(managed, dict):
            raise GitHubError("Manifest managed_files must be an object")
        ignored = manifest.get("ignored_files", {})
        if not isinstance(ignored, dict):
            raise GitHubError("Manifest ignored_files must be an object")
        normalized = {}
        for raw_path, value in managed.items():
            path = _safe_relative(str(raw_path))
            if isinstance(value, str):
                digest = value
            elif isinstance(value, dict):
                digest = str(value.get("sha256") or "")
            else:
                digest = ""
            if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest.lower()):
                raise GitHubError(f"Manifest has an invalid SHA-256 for {path}")
            normalized[path] = digest.lower()
        normalized_ignored = {}
        for raw_path, value in ignored.items():
            path = _safe_relative(str(raw_path))
            if not isinstance(value, dict):
                raise GitHubError(f"Manifest has an invalid ignored_files entry for {path}")
            local_digest = value.get("local_sha256")
            remote_digest = value.get("remote_sha256")
            for digest in (local_digest, remote_digest):
                if digest is not None and (
                    not isinstance(digest, str) or len(digest) != 64
                    or any(ch not in "0123456789abcdef" for ch in digest.lower())
                ):
                    raise GitHubError(f"Manifest has an invalid ignored SHA-256 for {path}")
            normalized_ignored[path] = {
                "local_sha256": local_digest.lower() if local_digest else None,
                "remote_sha256": remote_digest.lower() if remote_digest else None,
            }
        manifest = dict(manifest)
        manifest["managed_files"] = normalized
        manifest["ignored_files"] = normalized_ignored
        return manifest, str(entry.get("sha") or ""), True

    def preview(self) -> SyncPlan:
        self._assert_sync_allowed()
        local_files, package_version = self._load_package()
        head_sha, tree = self.github.get_recursive_tree()
        manifest, manifest_sha, manifest_exists = self._remote_manifest(tree)
        baseline = {
            path: digest for path, digest in dict(manifest.get("managed_files") or {}).items()
            if not str(path).casefold().startswith("chatgpt_instructions/")
        }
        ignored_files = {
            path: value for path, value in dict(manifest.get("ignored_files") or {}).items()
            if not str(path).casefold().startswith("chatgpt_instructions/")
        }
        plan = SyncPlan(
            repository=self.github.repository,
            branch=self.github.branch,
            head_sha=head_sha,
            package_version=package_version,
            managed_files=dict(baseline),
            ignored_files=ignored_files,
            manifest_exists=manifest_exists,
            manifest_sha=manifest_sha,
            manifest_old=manifest,
            local_data=local_files,
        )
        remote_hash_cache: dict[str, str] = {}
        preview_total = len(local_files) + len(baseline)
        preview_current = 0
        self._report_progress("Анализ файлов комплекта", 0, preview_total, f"Локальных файлов: {len(local_files)}; ранее синхронизированных: {len(baseline)}")

        def remote_bytes(path: str) -> bytes | None:
            entry = tree.get(path)
            if not entry or entry.get("type") != "blob":
                return None
            if path not in plan.remote_data:
                plan.remote_data[path] = self.github.read_bytes(path, max_bytes=MAX_FILE_BYTES)
            return plan.remote_data[path]

        def remote_hash(path: str) -> str | None:
            data = remote_bytes(path)
            if data is None:
                return None
            if path not in remote_hash_cache:
                remote_hash_cache[path] = _sha256(data)
            return remote_hash_cache[path]

        # Files currently present in the local package.
        for path, local_data in sorted(local_files.items()):
            preview_current += 1
            self._report_progress("Анализ файлов комплекта", preview_current, preview_total, f"Сверка {path}")
            local_hash = _sha256(local_data)
            base_hash = baseline.get(path)
            entry_at_path = tree.get(path)
            if entry_at_path and (entry_at_path.get("type") != "blob" or entry_at_path.get("mode") == "120000"):
                plan.conflicts.append({
                    "path": path, "reason": "remote_nonfile_collision",
                    "local_sha256": local_hash, "remote_sha256": None,
                    "base_sha256": base_hash, "manual_only": True,
                })
                continue
            parent_parts = PurePosixPath(path).parts[:-1]
            blocked_parent = None
            for index in range(1, len(parent_parts) + 1):
                parent_path = "/".join(parent_parts[:index])
                parent_entry = tree.get(parent_path)
                if parent_entry and parent_entry.get("type") != "tree":
                    blocked_parent = parent_path
                    break
            if blocked_parent:
                plan.conflicts.append({
                    "path": path, "reason": f"remote_file_blocks_directory:{blocked_parent}",
                    "local_sha256": local_hash, "remote_sha256": None,
                    "base_sha256": base_hash, "manual_only": True,
                })
                continue
            remote_hash_value = remote_hash(path)
            ignored_pair = plan.ignored_files.get(path)
            if ignored_pair is not None:
                if local_hash == remote_hash_value and remote_hash_value is not None:
                    plan.ignored_files.pop(path, None)
                    plan.managed_files[path] = local_hash
                    plan.unchanged.append(path)
                    continue
                if ignored_pair.get("local_sha256") == local_hash and ignored_pair.get("remote_sha256") == remote_hash_value:
                    plan.unchanged.append(path)
                    continue
                # The user previously chose to keep the remote version. A later
                # local edit is an explicit new publication intent: local wins,
                # while the previously kept remote bytes are backed up first.
                if ignored_pair.get("local_sha256") != local_hash:
                    plan.ignored_files.pop(path, None)
                    plan.writes[path] = local_data
                    plan.managed_files[path] = local_hash
                    if plan.remote_data.get(path) is not None and plan.remote_data[path] != local_data:
                        plan.backup_remote_paths.append(path)
                    continue
                plan.conflicts.append({
                    "path": path, "reason": "ignored_pair_changed",
                    "local_sha256": local_hash, "remote_sha256": remote_hash_value,
                    "base_sha256": None,
                })
                continue
            if base_hash is None:
                if remote_hash_value is None:
                    plan.writes[path] = local_data
                    plan.managed_files[path] = local_hash
                elif remote_hash_value == local_hash:
                    plan.managed_files[path] = local_hash
                    plan.adopted.append(path)
                else:
                    # bootstrap/package is the source of truth for managed paths.
                    # On first adoption, preserve the pre-existing GitHub file
                    # locally, then publish the local package version.
                    plan.writes[path] = local_data
                    plan.managed_files[path] = local_hash
                    if plan.remote_data.get(path) is not None:
                        plan.backup_remote_paths.append(path)
                continue

            if remote_hash_value is None:
                if local_hash == base_hash:
                    plan.conflicts.append({
                        "path": path, "reason": "remote_deleted",
                        "local_sha256": local_hash, "remote_sha256": None,
                        "base_sha256": base_hash,
                    })
                else:
                    # Local content was edited after the last sync. Restore it
                    # to GitHub automatically if the remote copy was deleted.
                    plan.writes[path] = local_data
                    plan.managed_files[path] = local_hash
            elif local_hash == remote_hash_value:
                plan.managed_files[path] = local_hash
                plan.unchanged.append(path)
            elif remote_hash_value == base_hash:
                plan.writes[path] = local_data
                plan.managed_files[path] = local_hash
            elif local_hash == base_hash:
                plan.conflicts.append({
                    "path": path, "reason": "remote_only_change",
                    "local_sha256": local_hash, "remote_sha256": remote_hash_value,
                    "base_sha256": base_hash,
                })
            else:
                # Both sides have changed, but the local bootstrap package is
                # explicitly authoritative. Keep a local copy of GitHub's edit
                # before publishing the local version.
                plan.writes[path] = local_data
                plan.managed_files[path] = local_hash
                if plan.remote_data.get(path) is not None:
                    plan.backup_remote_paths.append(path)

        # A keep-remote decision records both current sides. Repeated scans remain
        # quiet until one side changes again, including when the local file was absent.
        for path, ignored_pair in sorted(plan.ignored_files.items()):
            if path in local_files:
                continue
            if tree.get(path) and (tree[path].get("type") != "blob" or tree[path].get("mode") == "120000"):
                plan.conflicts.append({
                    "path": path, "reason": "remote_nonfile_collision",
                    "local_sha256": None, "remote_sha256": None,
                    "base_sha256": None, "manual_only": True,
                })
                continue
            remote_hash_value = remote_hash(path)
            if ignored_pair.get("local_sha256") is None and ignored_pair.get("remote_sha256") == remote_hash_value:
                plan.unchanged.append(path)
            else:
                plan.conflicts.append({
                    "path": path, "reason": "ignored_pair_changed",
                    "local_sha256": None, "remote_sha256": remote_hash_value,
                    "base_sha256": None,
                })

        # Files previously managed but now removed from the local package.
        for path, base_hash in sorted(baseline.items()):
            preview_current += 1
            self._report_progress("Анализ файлов комплекта", preview_current, preview_total, f"Проверка ранее синхронизированного {path}")
            if path in local_files or path in plan.ignored_files:
                continue
            if tree.get(path) and (tree[path].get("type") != "blob" or tree[path].get("mode") == "120000"):
                plan.conflicts.append({
                    "path": path, "reason": "remote_nonfile_collision",
                    "local_sha256": None, "remote_sha256": None,
                    "base_sha256": base_hash, "manual_only": True,
                })
                continue
            remote_hash_value = remote_hash(path)
            if remote_hash_value is None:
                plan.managed_files.pop(path, None)
            elif remote_hash_value == base_hash:
                plan.pending_deletes.append(path)
            else:
                plan.conflicts.append({
                    "path": path, "reason": "local_deleted_remote_changed",
                    "local_sha256": None, "remote_sha256": remote_hash_value,
                    "base_sha256": base_hash,
                })

        self._report_progress("Анализ файлов комплекта", preview_total, preview_total, f"Анализ завершён: {preview_total} проверок")
        return plan

    def apply(
        self,
        plan: SyncPlan,
        *,
        allow_deletes: bool = False,
        allow_conflict_deletes: bool = False,
        conflict_resolutions: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        self._assert_sync_allowed()
        if plan.repository != self.github.repository or plan.branch != self.github.branch:
            raise ValueError("Sync plan belongs to a different repository or branch")
        if self.github.get_branch_head() != plan.head_sha:
            raise GitHubError("Repository branch changed after preview. Check the changes again before publishing.")

        files_to_write = dict(plan.writes)
        delete_paths = list(plan.deletes)
        managed = dict(plan.managed_files)
        ignored = dict(plan.ignored_files)
        local_actions: list[tuple[str, str, bytes | None]] = []
        remote_backup_paths = set(plan.backup_remote_paths)
        resolutions = conflict_resolutions or {}
        unresolved: list[str] = []

        for conflict in plan.conflicts:
            path = conflict["path"]
            if conflict.get("manual_only"):
                unresolved.append(path)
                continue
            action = resolutions.get(path, "keep_remote")
            if action not in {"keep_remote", "take_local", "take_remote"}:
                raise ValueError(f"Invalid resolution for {path}: {action}")
            if action == "keep_remote":
                unresolved.append(path)
                local_data = plan.local_data.get(path)
                remote_data = plan.remote_data.get(path)
                ignored[path] = {
                    "local_sha256": _sha256(local_data) if local_data is not None else None,
                    "remote_sha256": _sha256(remote_data) if remote_data is not None else None,
                }
                continue
            ignored.pop(path, None)
            local_data = plan.local_data.get(path)
            remote_data = plan.remote_data.get(path)
            if action == "take_local":
                if remote_data is not None and local_data is not None and remote_data != local_data:
                    remote_backup_paths.add(path)
                if local_data is None:
                    if remote_data is not None:
                        if not allow_conflict_deletes:
                            raise ValueError(f"Explicit deletion confirmation is required for {path}")
                        delete_paths.append(path)
                    managed.pop(path, None)
                else:
                    files_to_write[path] = local_data
                    managed[path] = _sha256(local_data)
            else:  # take_remote
                if remote_data is None:
                    if local_data is not None and not allow_conflict_deletes:
                        raise ValueError(f"Explicit local deletion confirmation is required for {path}")
                    managed.pop(path, None)
                    local_actions.append(("delete", path, None))
                else:
                    managed[path] = _sha256(remote_data)
                    local_actions.append(("write", path, remote_data))

        if allow_deletes:
            delete_paths.extend(plan.pending_deletes)
            for path in plan.pending_deletes:
                managed.pop(path, None)
        else:
            for path in plan.pending_deletes:
                managed[path] = plan.managed_files[path]

        delete_paths = sorted(set(delete_paths) - set(files_to_write))
        manifest_payload = {
            "schema": MANIFEST_SCHEMA,
            "package": PACKAGE_NAME,
            "package_version": plan.package_version,
            "protocol_version": "chat-cloud-job/v2",
            "updated_at": _utc_now(),
            "managed_files": dict(sorted(managed.items())),
            "ignored_files": dict(sorted(ignored.items())),
        }
        old_manifest = plan.manifest_old
        manifest_changed = (
            not plan.manifest_exists
            or dict(old_manifest.get("managed_files") or {}) != manifest_payload["managed_files"]
            or dict(old_manifest.get("ignored_files") or {}) != manifest_payload["ignored_files"]
            or str(old_manifest.get("package_version") or "") != plan.package_version
            or str(old_manifest.get("protocol_version") or "") != manifest_payload["protocol_version"]
        )
        if manifest_changed:
            # A manifest-only commit is useful when the remote already contains all
            # package files but has never been initialized by this synchronizer.
            files_to_write[MANIFEST_PATH] = json.dumps(
                manifest_payload, ensure_ascii=False, indent=2
            ).encode("utf-8") + b"\n"

        backup_stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        repo_slug = self.github.repository.replace("/", "__") + "__" + self.github.branch.replace("/", "__")
        backed_up_remote: list[str] = []
        apply_total = len(remote_backup_paths) + (1 if files_to_write or delete_paths else 0) + len(local_actions)
        apply_current = 0
        self._report_progress("Публикация синхронизации", 0, apply_total, f"Резервных копий: {len(remote_backup_paths)}; файлов к публикации: {len(files_to_write)}; локальных действий: {len(local_actions)}")
        for relative in sorted(remote_backup_paths):
            remote_data = plan.remote_data.get(relative)
            if remote_data is None:
                continue
            backup = self.backup_root / repo_slug / "github_before_local_publish" / backup_stamp / relative
            _atomic_write(backup, remote_data)
            backed_up_remote.append(relative)
            apply_current += 1
            self._report_progress("Публикация синхронизации", apply_current, apply_total, f"Резервная копия {apply_current}/{apply_total}: {relative}")

        commit = None
        if files_to_write or delete_paths:
            self._report_progress("Публикация синхронизации", 0, 0, f"Отправка {len(files_to_write)} файлов и {len(delete_paths)} удалений в одном Git-коммите")
            commit = self.github.commit_tree_changes(
                files_to_write, delete_paths,
                f"Cloud Agent sync: {len(files_to_write)} file(s), {len(delete_paths)} deletion(s)",
                expected_head_sha=plan.head_sha,
            )
            apply_current += 1
            self._report_progress("Публикация синхронизации", apply_current, apply_total, "Git-коммит опубликован")

        # Apply remote-to-local conflict resolutions only after the Git commit succeeds.
        for action, relative, remote_data in local_actions:
            target = self.package_root.joinpath(*PurePosixPath(relative).parts)
            if target.exists() and target.is_file():
                backup = self.backup_root / repo_slug / backup_stamp / relative
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, backup)
            if action == "write" and remote_data is not None:
                _atomic_write(target, remote_data)
            elif action == "delete":
                try:
                    target.unlink()
                except FileNotFoundError:
                    pass
            apply_current += 1
            self._report_progress("Публикация синхронизации", apply_current, apply_total, f"Локальное действие {apply_current}/{apply_total}: {relative}")

        self._report_progress("Публикация синхронизации", apply_total, apply_total, "Синхронизация применена")
        return {
            "commit": commit.get("commit") if commit else None,
            "written": sorted(path for path in files_to_write if path != MANIFEST_PATH),
            "deleted": delete_paths,
            "adopted": sorted(plan.adopted),
            "backed_up_remote": backed_up_remote,
            "unresolved_conflicts": unresolved,
            "pending_deletions": [] if allow_deletes else sorted(plan.pending_deletes),
            "backup_root": str(self.backup_root),
        }
