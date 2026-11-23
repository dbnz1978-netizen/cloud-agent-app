from __future__ import annotations

import json

from app.cloud_agent.streams import LEGACY_MAIN_STREAM_ID
from collections.abc import Mapping


def read_completed_job_stream_ids(client, entries: Mapping[str, Mapping]) -> dict[str, str]:
    """Read stream ownership and map legacy main markers to the migrated ordinary stream."""
    stream_ids = {}
    base_plan = build_completed_cleanup_plan(entries)
    for job_id in base_plan["job_ids"]:
        raw, _sha = client.read_text(f"completed/{job_id}.json")
        marker = json.loads(raw)
        if not isinstance(marker, dict):
            raise ValueError(f"Invalid completed marker for job {job_id}")
        raw_stream_id = str(marker.get("stream_id") or "main")
        stream_ids[job_id] = LEGACY_MAIN_STREAM_ID if raw_stream_id == "main" else raw_stream_id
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
        requested_stream = str(stream_id or LEGACY_MAIN_STREAM_ID)
        if requested_stream == "main":
            requested_stream = LEGACY_MAIN_STREAM_ID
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
