from __future__ import annotations

import json
from collections.abc import Mapping


def read_completed_job_stream_ids(client, entries: Mapping[str, Mapping]) -> dict[str, str]:
    """Read the stream owner from terminal markers; legacy markers belong to main."""
    stream_ids = {}
    base_plan = build_completed_cleanup_plan(entries)
    for job_id in base_plan["job_ids"]:
        raw, _sha = client.read_text(f"completed/{job_id}.json")
        marker = json.loads(raw)
        if not isinstance(marker, dict):
            raise ValueError(f"Invalid completed marker for job {job_id}")
        stream_ids[job_id] = str(marker.get("stream_id") or "main")
    return stream_ids


def build_completed_cleanup_plan(
    entries: Mapping[str, Mapping],
    *,
    include_history: bool = False,
    stream_id: str | None = None,
    job_stream_ids: Mapping[str, str] | None = None,
) -> dict:
    """Select only data belonging to terminal jobs which are no longer queued/running.

    The completed marker is retained by default. Inbox/running markers always
    protect a job, including the short interval after a terminal marker appears.
    """
    paths = set(entries)
    terminal_ids = set()
    for path in paths:
        if not path.startswith("completed/") or not path.endswith(".json"):
            continue
        job_id = path[len("completed/"):-len(".json")]
        if not job_id or "/" in job_id or "\\" in job_id or job_id in {".", "..", ".gitkeep"}:
            continue
        marker = f"{job_id}.json"
        if f"inbox/{marker}" in paths or f"running/{marker}" in paths:
            continue
        terminal_ids.add(job_id)

    if stream_id is not None:
        ownership = job_stream_ids or {}
        requested_stream = str(stream_id or "main")
        terminal_ids = {
            job_id for job_id in terminal_ids
            if str(ownership.get(job_id) or "unknown") == requested_stream
        }

    selected: set[str] = set()
    for job_id in terminal_ids:
        result_path = f"results/{job_id}.json"
        if result_path in paths:
            selected.add(result_path)
        for root in ("uploads", "artifacts"):
            prefix = f"{root}/{job_id}/"
            selected.update(path for path in paths if path.startswith(prefix))
        if include_history:
            selected.add(f"completed/{job_id}.json")

    selected = {
        path for path in selected
        if path not in {"uploads/.gitkeep", "artifacts/.gitkeep", "results/.gitkeep", "completed/.gitkeep"}
    }
    total_bytes = 0
    for path in selected:
        try:
            total_bytes += max(0, int((entries.get(path) or {}).get("size") or 0))
        except (TypeError, ValueError, OverflowError):
            pass
    return {
        "job_ids": sorted(terminal_ids),
        "paths": sorted(selected),
        "files_count": len(selected),
        "jobs_count": len(terminal_ids),
        "total_bytes": total_bytes,
        "include_history": bool(include_history),
    }


SERVICE_DIRECTORIES = ("inbox", "running", "completed", "results", "uploads", "artifacts")
STREAM_BASE_FILES = frozenset({"readme.md"})
INSTRUCTION_PREFIX = "bootstrap/package/chatgpt_instructions/"
SYNC_METADATA_PREFIX = ".cloudagent/"


def _job_id_from_service_path(path: str) -> str:
    """Return the job id encoded by a known queue/storage path, or an empty string."""
    parts = str(path or "").replace("\\", "/").split("/")
    if len(parts) < 2 or parts[0] not in SERVICE_DIRECTORIES:
        return ""
    if parts[0] in {"uploads", "artifacts"}:
        return parts[1] if len(parts) >= 3 and parts[1] not in {"", ".", "..", ".gitkeep"} else ""
    filename = parts[1]
    if len(parts) != 2 or not filename.endswith(".json") or filename == ".gitkeep":
        return ""
    job_id = filename[:-5]
    if not job_id or job_id in {".", ".."} or "/" in job_id or "\\" in job_id:
        return ""
    return job_id


def _service_stream_owner(document: object, *, default_stream_id: str = "main") -> str:
    if not isinstance(document, dict):
        raise ValueError("Job metadata must be a JSON object.")
    value = str(document.get("stream_id") or default_stream_id).strip().casefold()
    return value or str(default_stream_id or "main").casefold()


def read_stream_job_owners(
    client,
    entries: Mapping[str, Mapping],
    *,
    default_stream_id: str = "main",
) -> dict[str, str]:
    """Read job ownership from queue/result JSON files, failing closed on malformed metadata.

    Older jobs without a stream_id are treated as belonging to the legacy main stream.
    """
    owners: dict[str, str] = {}
    for root in ("inbox", "running", "completed", "results"):
        for path in sorted(entries):
            if not path.startswith(f"{root}/"):
                continue
            job_id = _job_id_from_service_path(path)
            if not job_id:
                continue
            raw, _sha = client.read_text(path)
            try:
                document = json.loads(raw)
                owner = _service_stream_owner(document, default_stream_id=default_stream_id)
            except (TypeError, ValueError):
                # A dedicated repository can still be fully reset. On a shared
                # branch, malformed job metadata is treated as unowned and kept.
                owner = "__unknown__"
            previous = owners.get(job_id)
            if previous and previous != owner:
                owners[job_id] = "__conflict__"
            else:
                owners[job_id] = owner
    return owners


def _is_stream_base_path(path: str, managed_paths: object = ()) -> bool:
    normalized = str(path or "").replace("\\", "/").casefold()
    if normalized in STREAM_BASE_FILES:
        return True
    if normalized in {str(value).replace("\\", "/").casefold() for value in (managed_paths or ())}:
        return True
    if normalized.startswith(SYNC_METADATA_PREFIX):
        return True
    if normalized.startswith(INSTRUCTION_PREFIX):
        return True
    parts = normalized.split("/")
    return len(parts) == 2 and parts[0] in SERVICE_DIRECTORIES and parts[1] == ".gitkeep"


def build_stream_cleanup_plan(
    entries: Mapping[str, Mapping],
    *,
    stream_id: str,
    job_stream_ids: Mapping[str, str] | None = None,
    legacy_ids: object = (),
    shared_repository: bool = False,
    managed_paths: object = (),
) -> dict:
    """Plan a full workspace reset while preserving the stream's original service skeleton.

    Dedicated repository/branch: remove every current file except the service skeleton,
    instruction bundle, Cloud Agent sync metadata and the repository's initial README.
    Shared repository/branch: remove only files that can be attributed to this stream's
    jobs; unowned files are deliberately retained to protect neighbouring streams.
    Git history is not rewritten.
    """
    requested = {str(stream_id or "").strip().casefold()}
    if isinstance(legacy_ids, (list, tuple, set)):
        requested.update(str(value or "").strip().casefold() for value in legacy_ids if str(value or "").strip())
    requested.discard("")
    owners = {
        str(job_id): str(owner or "").strip().casefold()
        for job_id, owner in dict(job_stream_ids or {}).items()
    }

    job_ids = set(owners)
    running_ids = set()
    for raw_path in entries:
        path = str(raw_path or "").replace("\\", "/")
        job_id = _job_id_from_service_path(path)
        if job_id:
            job_ids.add(job_id)
            if path.startswith("running/"):
                running_ids.add(job_id)

    if shared_repository:
        selected_job_ids = {
            job_id for job_id in job_ids
            if owners.get(job_id, "") and owners.get(job_id, "") in requested
        }
    else:
        # A dedicated stream repository belongs entirely to the selected stream.
        selected_job_ids = set(job_ids)

    selected: set[str] = set()
    for raw_path in entries:
        path = str(raw_path or "").replace("\\", "/")
        if _is_stream_base_path(path, managed_paths):
            continue

        parts = path.split("/")
        root = parts[0] if parts else ""
        if root in SERVICE_DIRECTORIES:
            job_id = _job_id_from_service_path(path)
            if job_id and job_id in selected_job_ids:
                selected.add(path)
            elif not shared_repository and not job_id:
                # Remove stray files left inside a managed service folder on a
                # dedicated stream, but never remove the .gitkeep skeleton.
                selected.add(path)
            continue

        if not shared_repository:
            selected.add(path)

    selected = {
        path for path in selected
        if path not in {f"{folder}/.gitkeep" for folder in SERVICE_DIRECTORIES}
    }
    total_bytes = 0
    for path in selected:
        try:
            total_bytes += max(0, int((entries.get(path) or {}).get("size") or 0))
        except (TypeError, ValueError, OverflowError):
            pass

    active_job_ids = sorted(running_ids & selected_job_ids)
    return {
        "stream_id": str(stream_id or ""),
        "job_ids": sorted(selected_job_ids),
        "paths": sorted(selected),
        "files_count": len(selected),
        "jobs_count": len(selected_job_ids),
        "total_bytes": total_bytes,
        "active_job_ids": active_job_ids,
        "shared_repository": bool(shared_repository),
        "preserved_service_directories": list(SERVICE_DIRECTORIES),
    }


def read_stream_managed_paths(client, entries: Mapping[str, Mapping]) -> set[str]:
    """Return the package files tracked as part of the original Cloud Agent workspace."""
    manifest_path = ".cloudagent/manifest.json"
    if manifest_path not in entries:
        return set()
    raw, _sha = client.read_text(manifest_path)
    try:
        manifest = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("Манифест служебных файлов потока повреждён; очистка остановлена.") from exc
    if not isinstance(manifest, dict) or manifest.get("schema") != "cloud-agent-manifest/v1":
        raise ValueError("Неизвестный формат манифеста Cloud Agent; очистка остановлена.")
    managed_files = manifest.get("managed_files")
    if not isinstance(managed_files, dict):
        raise ValueError("В манифесте Cloud Agent отсутствует список базовых файлов.")
    result: set[str] = set()
    for raw_path in managed_files:
        path = str(raw_path or "").replace("\\", "/")
        parts = path.split("/")
        if (
            not path
            or path.startswith("/")
            or any(part in {"", ".", ".."} for part in parts)
            or parts[0].casefold() == ".cloudagent"
        ):
            raise ValueError(f"Манифест содержит небезопасный путь: {raw_path!r}")
        result.add(path.casefold())
    return result
