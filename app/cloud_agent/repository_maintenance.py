from __future__ import annotations

from collections.abc import Mapping


def build_completed_cleanup_plan(
    entries: Mapping[str, Mapping],
    *,
    include_history: bool = False,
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
        if not job_id or "/" in job_id or job_id == ".gitkeep":
            continue
        marker = f"{job_id}.json"
        if f"inbox/{marker}" in paths or f"running/{marker}" in paths:
            continue
        terminal_ids.add(job_id)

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
