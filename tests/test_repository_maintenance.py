from __future__ import annotations

from app.cloud_agent.repository_locks import repository_write_lock
from app.cloud_agent.repository_maintenance import (
    build_completed_cleanup_plan,
    read_completed_job_stream_ids,
    build_stream_cleanup_plan,
    read_stream_job_owners,
    read_stream_managed_paths,
)
from app.core.statistics import AgentStatistics


def test_completed_marker_stream_ids_default_legacy_jobs_to_main():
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

    assert ownership == {"main": "main", "site": "site_shop"}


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
        "main-job": "main",
        "site-job": "site_shop",
        "legacy-job": "main",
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


def test_full_stream_cleanup_preserves_only_initial_service_skeleton_and_instructions():
    entries = {
        "README.md": {"type": "blob", "size": 40},
        ".cloudagent/manifest.json": {"type": "blob", "size": 80},
        "bootstrap/package/CHATGPT_INSTRUCTIONS/START_HERE.md": {"type": "blob", "size": 900},
        "inbox/.gitkeep": {"type": "blob", "size": 1},
        "running/.gitkeep": {"type": "blob", "size": 1},
        "completed/.gitkeep": {"type": "blob", "size": 1},
        "results/.gitkeep": {"type": "blob", "size": 1},
        "uploads/.gitkeep": {"type": "blob", "size": 1},
        "artifacts/.gitkeep": {"type": "blob", "size": 1},
        "inbox/queued.json": {"type": "blob", "size": 100},
        "completed/old.json": {"type": "blob", "size": 20},
        "results/old.json": {"type": "blob", "size": 200},
        "uploads/old/input.zip": {"type": "blob", "size": 300},
        "artifacts/old/report.pdf": {"type": "blob", "size": 400},
        "site/index.html": {"type": "blob", "size": 500},
        "config.json": {"type": "blob", "size": 600},
        "package.json": {"type": "blob", "size": 90},
        "docs/REPOSITORY_SYNC_RU.md": {"type": "blob", "size": 120},
        "examples/job_template.json": {"type": "blob", "size": 130},
        "prompts/README_RU.md": {"type": "blob", "size": 140},
    }

    plan = build_stream_cleanup_plan(
        entries,
        stream_id="site_shop",
        job_stream_ids={"queued": "site_shop", "old": "site_shop"},
        managed_paths={
            "package.json",
            "docs/REPOSITORY_SYNC_RU.md",
            "examples/job_template.json",
            "prompts/README_RU.md",
        },
    )

    assert set(plan["paths"]) == {
        "inbox/queued.json",
        "completed/old.json",
        "results/old.json",
        "uploads/old/input.zip",
        "artifacts/old/report.pdf",
        "site/index.html",
        "config.json",
    }
    assert plan["jobs_count"] == 2
    assert plan["files_count"] == 7
    assert plan["total_bytes"] == 2120
    assert not any(path.endswith(".gitkeep") for path in plan["paths"])
    assert "README.md" not in plan["paths"]
    assert ".cloudagent/manifest.json" not in plan["paths"]
    assert "bootstrap/package/CHATGPT_INSTRUCTIONS/START_HERE.md" not in plan["paths"]


def test_full_stream_cleanup_on_shared_branch_only_removes_owned_jobs():
    entries = {
        "inbox/main-queued.json": {"type": "blob", "size": 10},
        "inbox/site-queued.json": {"type": "blob", "size": 10},
        "completed/main-done.json": {"type": "blob", "size": 10},
        "results/main-done.json": {"type": "blob", "size": 20},
        "completed/site-done.json": {"type": "blob", "size": 10},
        "results/site-done.json": {"type": "blob", "size": 30},
        "uploads/site-done/source.zip": {"type": "blob", "size": 40},
        "artifacts/site-done/output.bin": {"type": "blob", "size": 50},
        "artifacts/main-done/output.bin": {"type": "blob", "size": 60},
        "site/index.html": {"type": "blob", "size": 100},
        "bootstrap/package/CHATGPT_INSTRUCTIONS/START_HERE.md": {"type": "blob", "size": 900},
    }
    ownership = {
        "main-queued": "main",
        "site-queued": "site_shop",
        "main-done": "main",
        "site-done": "site_shop",
    }

    plan = build_stream_cleanup_plan(
        entries,
        stream_id="site_shop",
        job_stream_ids=ownership,
        shared_repository=True,
    )

    assert set(plan["paths"]) == {
        "inbox/site-queued.json",
        "completed/site-done.json",
        "results/site-done.json",
        "uploads/site-done/source.zip",
        "artifacts/site-done/output.bin",
    }
    assert plan["jobs_count"] == 1
    assert plan["total_bytes"] == 140
    assert "site/index.html" not in plan["paths"]
    assert "artifacts/main-done/output.bin" not in plan["paths"]


def test_full_stream_cleanup_does_not_guess_unknown_ownership_on_shared_branch():
    entries = {
        "results/orphan.json": {"type": "blob", "size": 10},
        "artifacts/orphan/output.bin": {"type": "blob", "size": 20},
    }
    plan = build_stream_cleanup_plan(
        entries,
        stream_id="site_shop",
        job_stream_ids={},
        shared_repository=True,
    )
    assert plan["paths"] == []
    assert plan["jobs_count"] == 0


def test_stream_job_ownership_reads_queued_running_and_result_records():
    class FakeClient:
        values = {
            "inbox/queued.json": '{"job_id":"queued","stream_id":"site_shop"}',
            "running/active.json": '{"job_id":"active","stream_id":"site_shop"}',
            "results/done.json": '{"job_id":"done","stream_id":"site_shop"}',
        }

        def read_text(self, path):
            return self.values[path], "sha"

    entries = {path: {"type": "blob", "size": 1} for path in FakeClient.values}
    assert read_stream_job_owners(FakeClient(), entries) == {
        "queued": "site_shop",
        "active": "site_shop",
        "done": "site_shop",
    }


def test_stream_cleanup_plan_reports_active_jobs_and_preserves_service_markers():
    entries = {
        "running/active.json": {"type": "blob", "size": 10},
        "results/active.json": {"type": "blob", "size": 20},
        "inbox/.gitkeep": {"type": "blob", "size": 1},
    }
    plan = build_stream_cleanup_plan(
        entries,
        stream_id="site_shop",
        job_stream_ids={"active": "site_shop"},
    )
    assert plan["active_job_ids"] == ["active"]
    assert "running/active.json" in plan["paths"]
    assert "results/active.json" in plan["paths"]
    assert "inbox/.gitkeep" not in plan["paths"]


def test_malformed_job_metadata_is_never_guessed_on_a_shared_branch():
    class FakeClient:
        def read_text(self, path):
            return "{not-json", "sha"

    entries = {"inbox/broken.json": {"type": "blob", "size": 12}}
    ownership = read_stream_job_owners(FakeClient(), entries)
    plan = build_stream_cleanup_plan(
        entries,
        stream_id="site_shop",
        job_stream_ids=ownership,
        shared_repository=True,
    )
    assert ownership == {"broken": "__unknown__"}
    assert plan["paths"] == []


def test_stream_managed_paths_are_loaded_from_the_cloud_agent_manifest():
    class FakeClient:
        def read_text(self, path):
            assert path == ".cloudagent/manifest.json"
            return (
                '{"schema":"cloud-agent-manifest/v1","managed_files":'
                '{"package.json":"abc","docs/REPOSITORY_SYNC_RU.md":"def"}}',
                "sha",
            )

    paths = read_stream_managed_paths(
        FakeClient(),
        {".cloudagent/manifest.json": {"type": "blob", "size": 100}},
    )
    assert paths == {"package.json", "docs/REPOSITORY_SYNC_RU.md"}


def test_invalid_cloud_agent_manifest_stops_full_stream_cleanup():
    import pytest

    class FakeClient:
        def read_text(self, path):
            return '{"schema":"wrong","managed_files":{}}', "sha"

    with pytest.raises(ValueError, match="манифеста"):
        read_stream_managed_paths(
            FakeClient(),
            {".cloudagent/manifest.json": {"type": "blob", "size": 100}},
        )
