from __future__ import annotations

from app.cloud_agent.repository_locks import repository_write_lock
from app.cloud_agent.repository_maintenance import build_completed_cleanup_plan, read_completed_job_stream_ids
from app.core.statistics import AgentStatistics


def test_completed_marker_stream_ids_map_legacy_jobs_to_migrated_stream():
    class FakeClient:
        def read_text(self, path):
            values = {
                "completed/main.json": '{"job_id":"main","status":"completed"}',
                "completed/site.json": '{"job_id":"site","stream_id":"site_shop"}',
            }
            return values[path], "sha"

    entries = {
        "completed/main.json": {"type": "blob", "size": 10},
        "completed/site.json": {"type": "blob", "size": 10},
        "running/active.json": {"type": "blob", "size": 10},
    }

    ownership = read_completed_job_stream_ids(FakeClient(), entries)

    assert ownership == {"main": "legacy_main", "site": "site_shop"}


def test_cleanup_plan_only_selects_files_for_terminal_jobs():
    entries = {
        "completed/done.json": {"type": "blob", "size": 20},
        "results/done.json": {"type": "blob", "size": 100},
        "uploads/done/input.zip": {"type": "blob", "size": 200},
        "artifacts/done/report.pdf": {"type": "blob", "size": 300},
        "completed/active.json": {"type": "blob", "size": 20},
        "running/active.json": {"type": "blob", "size": 10},
        "results/active.json": {"type": "blob", "size": 100},
        "artifacts/active/output.bin": {"type": "blob", "size": 500},
        "completed/queued.json": {"type": "blob", "size": 20},
        "inbox/queued.json": {"type": "blob", "size": 10},
        "uploads/queued/source.txt": {"type": "blob", "size": 80},
        "completed/.gitkeep": {"type": "blob", "size": 1},
        "artifacts/.gitkeep": {"type": "blob", "size": 1},
        "bootstrap/package/CHATGPT_INSTRUCTIONS/START_HERE.md": {"type": "blob", "size": 900},
        "config.json": {"type": "blob", "size": 700},
    }

    plan = build_completed_cleanup_plan(entries)

    assert plan["job_ids"] == ["done"]
    assert set(plan["paths"]) == {
        "results/done.json",
        "uploads/done/input.zip",
        "artifacts/done/report.pdf",
    }
    assert plan["files_count"] == 3
    assert plan["jobs_count"] == 1
    assert plan["total_bytes"] == 600
    assert not any(path.startswith(("inbox/", "running/", "completed/")) for path in plan["paths"])
    assert not any(path.startswith("bootstrap/") or path == "config.json" for path in plan["paths"])


def test_cleanup_can_optionally_remove_history_markers_but_not_gitkeep():
    entries = {
        "completed/done.json": {"type": "blob", "size": 20},
        "results/done.json": {"type": "blob", "size": 100},
        "completed/.gitkeep": {"type": "blob", "size": 1},
        "results/.gitkeep": {"type": "blob", "size": 1},
    }

    plan = build_completed_cleanup_plan(entries, include_history=True)

    assert set(plan["paths"]) == {"completed/done.json", "results/done.json"}
    assert plan["total_bytes"] == 120
    assert plan["include_history"] is True


def test_active_or_queued_job_is_never_selected_even_if_it_has_a_completed_marker():
    entries = {
        "completed/race.json": {"type": "blob", "size": 1},
        "running/race.json": {"type": "blob", "size": 1},
        "results/race.json": {"type": "blob", "size": 50},
        "artifacts/race/out.bin": {"type": "blob", "size": 70},
        "completed/queued.json": {"type": "blob", "size": 1},
        "inbox/queued.json": {"type": "blob", "size": 1},
        "results/queued.json": {"type": "blob", "size": 50},
        "uploads/queued/in.txt": {"type": "blob", "size": 70},
    }

    plan = build_completed_cleanup_plan(entries, include_history=True)

    assert plan["paths"] == []
    assert plan["jobs_count"] == 0


def test_cleanup_plan_only_selects_the_requested_stream_when_a_branch_is_shared():
    entries = {
        "completed/main-job.json": {"type": "blob", "size": 10},
        "results/main-job.json": {"type": "blob", "size": 100},
        "artifacts/main-job/out.bin": {"type": "blob", "size": 200},
        "completed/site-job.json": {"type": "blob", "size": 10},
        "results/site-job.json": {"type": "blob", "size": 100},
        "artifacts/site-job/out.bin": {"type": "blob", "size": 300},
        "completed/legacy-job.json": {"type": "blob", "size": 10},
        "results/legacy-job.json": {"type": "blob", "size": 100},
    }
    ownership = {
        "main-job": "legacy_main",
        "site-job": "site_shop",
        "legacy-job": "legacy_main",
    }

    plan = build_completed_cleanup_plan(
        entries, stream_id="site_shop", job_stream_ids=ownership,
    )

    assert plan["job_ids"] == ["site-job"]
    assert set(plan["paths"]) == {
        "results/site-job.json",
        "artifacts/site-job/out.bin",
    }


def test_repository_write_lock_is_shared_by_repository_and_branch():
    first = repository_write_lock("Owner/Queue", "main")
    second = repository_write_lock("owner/queue", "main")
    other_branch = repository_write_lock("owner/queue", "worker")
    other_repo = repository_write_lock("owner/other", "main")

    assert first is second
    assert first is not other_branch
    assert first is not other_repo


def test_statistics_reset_clears_only_counters_and_preserves_atomic_file(tmp_path):
    path = tmp_path / "cloud_agent_stats.json"
    stats = AgentStatistics(path)
    stats.increment(accepted=4, sent=3, errors=2)

    reset = stats.reset()

    assert reset["accepted"] == 0
    assert reset["sent"] == 0
    assert reset["errors"] == 0
    assert reset["updated_at"]
    assert stats.snapshot() == reset
    assert path.is_file()



def test_cleanup_can_select_migrated_legacy_main_stream():
    from app.cloud_agent.streams import LEGACY_MAIN_STREAM_ID

    entries = {
        "completed/old.json": {"type": "blob", "size": 5},
        "results/old.json": {"type": "blob", "size": 50},
    }
    ownership = {"old": LEGACY_MAIN_STREAM_ID}
    plan = build_completed_cleanup_plan(
        entries, stream_id="main", job_stream_ids=ownership,
    )
    assert plan["job_ids"] == ["old"]
    assert plan["paths"] == ["results/old.json"]
