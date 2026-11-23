from __future__ import annotations

import base64
import json
import zipfile
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.cloud_agent.agent import CloudAgent, _safe_input_path, _safe_job_id, _safe_output_files
from app.cloud_agent.github_client import GitHubClient, GitHubError
from app.cloud_agent.runtime_manager import _safe_extract, _extract_version, _browser_versions_match
from app.core.config import ConfigStore
from app.core.secret_store import (
    protect_secret, unprotect_secret, configure_default_vault, create_vault, lock_vault,
)
from app.sandbox.bootstrap import extract_domain, read_saved_key, save_key





@pytest.fixture
def unlocked_test_vault(tmp_path: Path):
    vault_path = tmp_path / "portable" / "data" / "vault" / "secrets.vault"
    configure_default_vault(vault_path)
    create_vault("Test master passphrase 2026!", vault_path)
    try:
        yield vault_path
    finally:
        lock_vault()
        configure_default_vault(None)



def test_chrome_and_chromedriver_version_match_ignores_driver_revision_hash():
    chrome = "Google Chrome for Testing 158.0.8127.36"
    driver = "ChromeDriver 158.0.8127.36 (14d6f648e8cd7ad750a4044200ce94d3321be260-refs/branch-heads/8127@{#1691})"

    assert _extract_version(chrome) == "158.0.8127.36"
    assert _extract_version(driver) == "158.0.8127.36"
    assert _browser_versions_match(chrome, driver)


def test_chrome_and_chromedriver_version_mismatch_is_still_rejected():
    assert not _browser_versions_match(
        "Google Chrome for Testing 158.0.8127.36",
        "ChromeDriver 157.0.8110.12 (some-revision)",
    )


def test_unreadable_browser_version_is_not_accepted():
    assert not _browser_versions_match("Chrome unavailable", "ChromeDriver unavailable")

def test_job_id_rejects_path_traversal_and_accepts_uuidish_ids():
    assert _safe_job_id("job_20261119-001.a") == "job_20261119-001.a"
    for value in ("", "../x", "a/b", "a\\b", "a b", ".", ".."):
        with pytest.raises(ValueError):
            _safe_job_id(value)


def test_input_path_is_confined_to_the_job_upload_directory():
    assert _safe_input_path("uploads/job123/source.zip", "job123") == "uploads/job123/source.zip"
    for value in (
        "uploads/other/file.zip",
        "uploads/job123/../secret.txt",
        "uploads/job123\\..\\secret.txt",
        "/uploads/job123/file.zip",
        "inbox/job123.json",
    ):
        with pytest.raises(ValueError):
            _safe_input_path(value, "job123")


def test_chatgpt_code_environment_is_injected_without_a_separate_chat_layer(tmp_path: Path):
    wrapped = CloudAgent._add_job_environment(
        "print('ready')", "job123", tmp_path / "input", tmp_path / "output"
    )
    assert "CLOUD_AGENT_JOB_ID" in wrapped
    assert "CLOUD_AGENT_INPUT_DIR" in wrapped
    assert "CLOUD_AGENT_OUTPUT_DIR" in wrapped
    assert "print('ready')" in wrapped


def test_sandbox_artifacts_are_staged_for_cloud_upload(tmp_path: Path):
    source = tmp_path / "sandbox-artifacts"
    destination = tmp_path / "cloud-output"
    (source / "nested").mkdir(parents=True)
    (source / "nested" / "report.txt").write_text("done", encoding="utf-8")
    destination.mkdir()

    warnings = CloudAgent._stage_sandbox_artifacts(source, destination)

    assert warnings == []
    assert (destination / "nested" / "report.txt").read_text(encoding="utf-8") == "done"


def test_output_walker_skips_symlink_files_and_directories(tmp_path: Path):
    root = tmp_path / "output"
    root.mkdir()
    good = root / "good.txt"
    good.write_text("yes", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    link = root / "linked.txt"
    link.symlink_to(outside)

    files, skipped = _safe_output_files(root)

    assert [entry[0] for entry in files] == ["good.txt"]
    assert any("не обычный файл" in item for item in skipped)


def test_github_client_encodes_repository_paths_and_validates_repo():
    client = GitHubClient("ghp_" + "x" * 30, "dbnz1978-netizen/chatgpt-cloud-agent", "main")
    try:
        assert client._url("uploads/job id/file#1.zip").endswith("/uploads/job%20id/file%231.zip")
        with pytest.raises(ValueError):
            GitHubClient("ghp_" + "x" * 30, "not-a-repo")
    finally:
        client.close()


def test_github_contents_endpoints_include_contents_path():
    client = GitHubClient("ghp_" + "x" * 30, "owner/repo", "main")
    try:
        assert client._contents_url("inbox/.gitkeep") == (
            "https://api.github.com/repos/owner/repo/contents/inbox/.gitkeep"
        )
        assert client._url("git/ref/heads/main") == (
            "https://api.github.com/repos/owner/repo/git/ref/heads/main"
        )
    finally:
        client.close()


def test_contents_read_and_create_use_correct_endpoint():
    client = GitHubClient("ghp_" + "x" * 30, "owner/repo", "main")
    calls = []

    class Response:
        def __init__(self, status_code, payload=None):
            self.status_code = status_code
            self.content = b"{}" if payload is not None else b""
            self._payload = payload or {}
            self.text = ""

        def json(self):
            return self._payload

    def fake_request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        if method == "GET":
            return Response(404, {"message": "Not Found"})
        return Response(201, {"content": {"path": "inbox/.gitkeep"}})

    client.session.request = fake_request
    try:
        with pytest.raises(GitHubError, match="not found"):
            client.read_text("inbox/.gitkeep")
        client.write_text("inbox/.gitkeep", "ready\n", "Initialize inbox")
        expected = "https://api.github.com/repos/owner/repo/contents/inbox/.gitkeep"
        assert calls[0][1] == expected
        assert calls[1][1] == expected
        assert calls[1][2]["json"]["branch"] == "main"
    finally:
        client.close()


def test_github_client_raw_download_enforces_size_limit():
    client = GitHubClient("ghp_" + "x" * 30, "owner/repo")
    response = Mock()
    response.status_code = 200
    response.iter_content.return_value = [b"1234", b"5678"]
    response.headers = {"Content-Length": "8"}
    client.session.get = Mock(return_value=response)
    try:
        progress = []
        with pytest.raises(GitHubError, match="exceeds"):
            client.read_bytes("uploads/job/file.zip", max_bytes=5, progress=lambda current, total: progress.append((current, total)))
        assert progress == [(0, 8), (4, 8)]
        assert client.session.get.call_args.args[0] == (
            "https://api.github.com/repos/owner/repo/contents/uploads/job/file.zip"
        )
        response.close.assert_called_once()
    finally:
        client.close()


def test_github_binary_upload_uses_git_blob_tree_commit_and_ref_update():
    client = GitHubClient("ghp_" + "x" * 30, "owner/repo", "main")
    calls = []
    responses = {
        ("GET", "git/ref/heads/main"): {"object": {"sha": "parent"}},
        ("GET", "git/commits/parent"): {"tree": {"sha": "base-tree"}},
        ("POST", "git/blobs"): {"sha": "blob-sha"},
        ("POST", "git/trees"): {"sha": "tree-sha"},
        ("POST", "git/commits"): {"sha": "commit-sha"},
        ("PATCH", "git/refs/heads/main"): {"ok": True},
    }

    def fake_request(method, path="", **kwargs):
        calls.append((method, path, kwargs))
        return responses[(method, path)]

    client._request = fake_request
    progress = []
    try:
        result = client.write_files(
            {"artifacts/job/result.bin": b"\x00\x01data"},
            "upload results",
            progress=lambda current, total, detail: progress.append((current, total, detail)),
        )
        assert result["commit"] == "commit-sha"
        assert progress[0][0:2] == (6, 6)
        assert progress[-1][0:2] == (6, 6)
        assert progress[-1][2] == "Коммит опубликован"
        assert result["files"] == ["artifacts/job/result.bin"]
        assert [call[:2] for call in calls][-1] == ("PATCH", "git/refs/heads/main")
        blob_call = next(call for call in calls if call[:2] == ("POST", "git/blobs"))
        assert blob_call[2]["json"]["encoding"] == "base64"
    finally:
        client.close()


@pytest.mark.parametrize("member_name", ["../outside.txt", r"..\outside.txt", r"C:\outside.txt"])
def test_runtime_zip_extraction_rejects_traversal(tmp_path: Path, member_name: str):
    archive = tmp_path / "unsafe.zip"
    destination = tmp_path / "target"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(member_name, "bad")
    with pytest.raises(RuntimeError, match="недопустимый путь"):
        _safe_extract(archive, destination)
    assert not (tmp_path / "outside.txt").exists()


def test_config_is_atomic_and_secrets_round_trip(tmp_path: Path, unlocked_test_vault):
    store = ConfigStore(tmp_path / "config.json")
    store.save({"cloud_agent": {"poll_seconds": 20}})
    loaded = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert loaded["cloud_agent"]["poll_seconds"] == 20
    protected = protect_secret("test-secret-value")
    assert unprotect_secret(protected) == "test-secret-value"


def test_existing_hosting_key_format_is_preserved(tmp_path: Path, unlocked_test_vault):
    domain = "example.com"
    encoded = base64.b64encode(domain.encode("utf-8")).decode("ascii").rstrip("=")
    key = f"header.{encoded}.signature"
    assert extract_domain(key) == domain
    config_path = tmp_path / "sbx_config.json"
    save_key(config_path, key, domain)
    assert read_saved_key(config_path) == (key, domain)
    saved_document = json.loads(config_path.read_text(encoding="utf-8"))
    assert "api_key" not in saved_document
    assert saved_document["site_key_ref"].startswith("vault:v1:")
    assert key not in config_path.read_text(encoding="utf-8")
    assert key not in unlocked_test_vault.read_text(encoding="utf-8")


def test_rejected_job_gets_terminal_marker_and_queue_files_are_removed():
    class FakeGitHub:
        def __init__(self):
            self.writes = {}
            self.deletes = []

        def write_text(self, path, content, message, sha=None):
            self.writes[path] = json.loads(content)

        def read_text(self, path):
            if path in {"inbox/badjob.json", "running/badjob.json"}:
                return "{}", path + "-sha"
            raise GitHubError("not found")

        def delete(self, path, sha, message):
            self.deletes.append(path)

    agent = object.__new__(CloudAgent)
    class FakeStats:
        def __init__(self): self.values = {"accepted": 0, "sent": 0, "errors": 0}
        def increment(self, **kwargs):
            for key, amount in kwargs.items(): self.values[key] += amount
    agent.statistics = FakeStats()
    agent.github = FakeGitHub()
    agent._reject_inbox_job("badjob.json", ValueError("bad schema"))

    assert agent.github.writes["results/badjob.json"]["status"] == "failed"
    assert agent.github.writes["completed/badjob.json"]["status"] == "failed"
    assert set(agent.github.deletes) == {"inbox/badjob.json", "running/badjob.json"}


def test_end_to_end_job_downloads_input_and_returns_sandbox_artifacts(tmp_path: Path):
    import threading

    job_id = "job123"
    job = {
        "schema": "chat-cloud-job/v2",
        "job_id": job_id,
        "operation": "python",
        "filename": "task.py",
        "timeout_seconds": 30,
        "input_files": [{"path": f"uploads/{job_id}/source.txt", "name": "source.txt"}],
        "python_code": "print('processed')",
    }
    artifact_root = tmp_path / "sandbox-artifacts"
    (artifact_root / "nested").mkdir(parents=True)
    (artifact_root / "nested" / "generated.txt").write_text("generated", encoding="utf-8")

    class FakeConfig:
        def snapshot(self):
            return {"sandbox": {"risk_acknowledged": True}}

    class FakeGitHub:
        def __init__(self):
            self.text_writes = {}
            self.binary_writes = {}
            self.deletes = []

        def read_text(self, path):
            if path == f"inbox/{job_id}.json":
                return json.dumps(job), "input-sha"
            if path == f"running/{job_id}.json":
                return "{}", "running-sha"
            raise AssertionError(path)

        def read_bytes(self, path, max_bytes, progress=None):
            assert path == f"uploads/{job_id}/source.txt"
            data = b"input data"
            if progress is not None:
                progress(0, len(data))
                progress(len(data), len(data))
            return data

        def write_text(self, path, content, message, sha=None):
            self.text_writes[path] = json.loads(content) if content.startswith("{") else content

        def write_files(self, files, message, progress=None):
            self.binary_writes.update(files)
            if progress is not None:
                total = sum(len(data) for data in files.values())
                current = 0
                for index, (path, data) in enumerate(files.items(), start=1):
                    current += len(data)
                    progress(current, total, f"{index}/{len(files)} · {path}")
                progress(total, total, "Коммит опубликован")

        def delete(self, path, sha, message):
            self.deletes.append(path)

    class FakeSandbox:
        def __init__(self):
            self.cleaned = []
            self.code = ""

        def run_code(self, code, **kwargs):
            self.code = code
            return {"status": "ok", "exit_code": 0, "stdout": "processed", "stderr": ""}, "local-job-1"

        def result_dir(self, job):
            assert job == "local-job-1"
            return artifact_root

        def cleanup_job(self, job):
            self.cleaned.append(job)
            return True

    agent = object.__new__(CloudAgent)
    class FakeStats:
        def __init__(self): self.values = {"accepted": 0, "sent": 0, "errors": 0}
        def increment(self, **kwargs):
            for key, amount in kwargs.items(): self.values[key] += amount
    agent.statistics = FakeStats()
    agent.config = FakeConfig()
    agent.github = FakeGitHub()
    agent.sandbox = FakeSandbox()
    agent.stop_event = threading.Event()
    agent.repository = "owner/repo"
    agent.on_status = lambda message: None
    class FakeSpeech:
        def __init__(self):
            self.events = []
        def notify(self, event, message):
            self.events.append((event, message))
    agent.speech = FakeSpeech()

    # Keep the test's transient job workspace separate from the global user-data directory.
    import app.cloud_agent.agent as agent_module
    old_jobs_root = agent_module.JOBS_ROOT
    agent_module.JOBS_ROOT = tmp_path / "jobs"
    try:
        agent._process_job({"name": f"{job_id}.json", "type": "file"})
    finally:
        agent_module.JOBS_ROOT = old_jobs_root

    result = agent.github.text_writes[f"results/{job_id}.json"]
    assert result["status"] == "completed"
    assert result["input_files"][0]["sha256"]
    assert result["output_files"][0]["path"] == f"artifacts/{job_id}/nested/generated.txt"
    assert agent.github.binary_writes[f"artifacts/{job_id}/nested/generated.txt"] == b"generated"
    assert "CLOUD_AGENT_INPUT_DIR" in agent.sandbox.code
    assert agent.sandbox.cleaned == ["local-job-1"]
    assert agent.github.deletes == [f"inbox/{job_id}.json", f"running/{job_id}.json"]
    assert [event for event, _message in agent.speech.events] == ["receive", "send"]
    assert not (tmp_path / "jobs" / job_id).exists()



def test_json_task_runner_embeds_json_as_data_not_python_source():
    spec = {"tasks": [{"name": "filesystem.list", "parameters": {"path": "C:/Users/Test/Desktop"}}]}
    code = CloudAgent._build_json_task_runner_code(spec)
    compile(code, "json-task-runner.py", "exec")
    assert "deepseekchat_task_dispatcher" in code
    assert "dispatch_many" in code
    assert "filesystem.list" in code
    assert "exec(" not in code
    assert "eval(" not in code


def test_queue_poll_interval_is_fixed_at_five_seconds(tmp_path, monkeypatch, unlocked_test_vault):
    monkeypatch.setattr("app.cloud_agent.agent.JOBS_ROOT", tmp_path / "jobs")
    for configured in (1, 5, 15, 3600, 9000):
        store = ConfigStore(tmp_path / f"config-{configured}.json")
        store.save({"cloud_agent": {"poll_seconds": configured}})
        agent = CloudAgent(store)
        assert agent.poll_seconds == 5
        assert agent.github is None


def test_automatic_worker_count_uses_streams_cpu_and_available_memory(monkeypatch):
    from app.cloud_agent.agent import recommended_worker_count

    monkeypatch.setattr("app.cloud_agent.agent.os.cpu_count", lambda: 8)
    monkeypatch.setattr(
        "app.cloud_agent.agent._available_memory_bytes",
        lambda: 8 * 1024 * 1024 * 1024,
    )
    assert recommended_worker_count(0) == 1
    assert recommended_worker_count(2) == 2
    assert recommended_worker_count(6) == 4

    monkeypatch.setattr(
        "app.cloud_agent.agent._available_memory_bytes",
        lambda: 2 * 1024 * 1024 * 1024,
    )
    assert recommended_worker_count(6) == 1


def test_statistics_track_accepted_sent_and_errors_and_persist(tmp_path):
    from app.core.statistics import AgentStatistics

    path = tmp_path / "cloud_agent_stats.json"
    stats = AgentStatistics(path)
    assert stats.snapshot()["accepted"] == 0
    stats.increment(accepted=2)
    stats.increment(sent=1, errors=1)
    loaded = AgentStatistics(path).snapshot()
    assert loaded["accepted"] == 2
    assert loaded["sent"] == 1
    assert loaded["errors"] == 1
    assert loaded["updated_at"]


def test_poll_interval_normalizer_handles_malformed_config_values():
    from app.core.config import normalize_poll_seconds

    assert normalize_poll_seconds("bad") == 15
    assert normalize_poll_seconds(None) == 15
    assert normalize_poll_seconds(2) == 5
    assert normalize_poll_seconds(15) == 15
    assert normalize_poll_seconds(3600) == 3600
    assert normalize_poll_seconds(4000) == 3600



def test_removed_stream_controls_are_migrated_out_of_existing_config(tmp_path):
    path = tmp_path / "legacy-config.json"
    path.write_text(json.dumps({
        "cloud_agent": {
            "poll_seconds": 45,
            "poll_min_seconds": 5,
            "poll_max_seconds": 3600,
            "max_concurrent_jobs": 8,
        },
        "sandbox": {"risk_acknowledged": False},
    }), encoding="utf-8")

    store = ConfigStore(path)
    snapshot = store.snapshot()

    assert snapshot["cloud_agent"]["poll_seconds"] == 5
    assert "poll_min_seconds" not in snapshot["cloud_agent"]
    assert "poll_max_seconds" not in snapshot["cloud_agent"]
    assert "max_concurrent_jobs" not in snapshot["cloud_agent"]
    assert snapshot["sandbox"]["risk_acknowledged"] is True
