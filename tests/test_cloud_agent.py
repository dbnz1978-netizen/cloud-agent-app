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





def test_github_text_upsert_recovers_when_file_appears_between_read_and_create():
    client = GitHubClient("ghp_" + "x" * 30, "owner/repo", "main")
    reads = iter([
        GitHubError("GitHub resource not found: results/job.json"),
        ("previous content", "existing-blob-sha"),
    ])
    writes = []

    def fake_read_text(path):
        assert path == "results/job.json"
        value = next(reads)
        if isinstance(value, Exception):
            raise value
        return value

    def fake_write_text(path, content, message, sha=None):
        writes.append((path, content, sha))
        if len(writes) == 1:
            assert sha is None
            raise GitHubError('GitHub HTTP 422: "sha" wasn\'t supplied.')
        return {"content": {"path": path, "sha": "updated-blob-sha"}}

    client.read_text = fake_read_text
    client.write_text = fake_write_text
    try:
        result = client.write_text_upsert("results/job.json", "new content", "publish result")
        assert result["content"]["sha"] == "updated-blob-sha"
        assert writes == [
            ("results/job.json", "new content", None),
            ("results/job.json", "new content", "existing-blob-sha"),
        ]
    finally:
        client.close()


def test_github_text_upsert_refreshes_sha_after_concurrent_update():
    client = GitHubClient("ghp_" + "x" * 30, "owner/repo", "main")
    reads = iter([("old content", "old-sha"), ("newer content", "newer-sha")])
    writes = []

    client.read_text = lambda path: next(reads)

    def fake_write_text(path, content, message, sha=None):
        writes.append(sha)
        if len(writes) == 1:
            raise GitHubError("GitHub HTTP 409: file sha does not match")
        return {"content": {"sha": "final-sha"}}

    client.write_text = fake_write_text
    try:
        result = client.write_text_upsert("results/job.json", "wanted", "publish result")
        assert result["content"]["sha"] == "final-sha"
        assert writes == ["old-sha", "newer-sha"]
    finally:
        client.close()


def test_github_text_upsert_does_not_commit_identical_content():
    client = GitHubClient("ghp_" + "x" * 30, "owner/repo", "main")
    writes = []
    client.read_text = lambda path: ("same content", "same-sha")
    client.write_text = lambda *args, **kwargs: writes.append((args, kwargs))
    try:
        result = client.write_text_upsert("results/job.json", "same content", "publish result")
        assert result["unchanged"] is True
        assert result["content"]["sha"] == "same-sha"
        assert writes == []
    finally:
        client.close()


def test_github_text_if_absent_does_not_overwrite_file_created_by_another_writer():
    client = GitHubClient("ghp_" + "x" * 30, "owner/repo", "main")
    reads = iter([
        GitHubError("GitHub resource not found: inbox/.gitkeep"),
        ("custom marker", "custom-sha"),
    ])
    writes = []

    def fake_read_text(path):
        value = next(reads)
        if isinstance(value, Exception):
            raise value
        return value

    def fake_write_text(path, content, message, sha=None):
        writes.append((path, content, sha))
        raise GitHubError('GitHub HTTP 422: "sha" wasn\'t supplied.')

    client.read_text = fake_read_text
    client.write_text = fake_write_text
    try:
        result = client.write_text_if_absent("inbox/.gitkeep", "managed marker", "initialize inbox")
        assert result["unchanged"] is True
        assert result["content"]["sha"] == "custom-sha"
        assert writes == [("inbox/.gitkeep", "managed marker", None)]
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
    assert loaded["cloud_agent"]["poll_seconds"] == 5
    assert loaded["sandbox"]["risk_acknowledged"] is True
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

        def write_text_upsert(self, path, content, message):
            self.write_text(path, content, message)
            return {"content": {"sha": path + "-sha"}}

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




def test_rejection_repairs_missing_completion_marker_without_overwriting_success():
    job_id = "published-result"
    result_document = {
        "schema": "chat-cloud-result/v2",
        "job_id": job_id,
        "stream_id": "stream-1",
        "status": "completed",
        "source_sha": "source-sha",
        "finished_at": "2026-11-25T18:00:00Z",
        "output_files": [{"name": "report.txt"}],
    }
    running_document = {
        "job_id": job_id,
        "status": "running",
        "source_sha": "source-sha",
    }

    class FakeGitHub:
        repository = "owner/repo"
        branch = "main"

        def __init__(self):
            self.writes = {}
            self.deletes = []

        def read_text(self, path):
            if path == f"results/{job_id}.json":
                return json.dumps(result_document), "result-sha"
            if path == f"running/{job_id}.json":
                return json.dumps(running_document), "running-sha"
            raise GitHubError("not found")

        def write_text_upsert(self, path, content, message):
            self.writes[path] = json.loads(content)
            return {"content": {"sha": path + "-sha"}}

        def delete(self, path, sha, message):
            self.deletes.append(path)

    class FakeStats:
        def __init__(self):
            self.values = {"accepted": 0, "sent": 0, "errors": 0}
        def increment(self, **kwargs):
            for key, amount in kwargs.items():
                self.values[key] += amount

    agent = object.__new__(CloudAgent)
    agent.statistics = FakeStats()
    agent.on_status = lambda _message: None
    github = FakeGitHub()

    agent._reject_inbox_job(f"{job_id}.json", RuntimeError("transient publish issue"), github=github)

    assert f"results/{job_id}.json" not in github.writes
    repaired = github.writes[f"completed/{job_id}.json"]
    assert repaired["status"] == "completed"
    assert repaired["source_sha"] == "source-sha"
    assert repaired["output_files"] == 1
    assert github.deletes == [f"running/{job_id}.json"]
    assert agent.statistics.values == {"accepted": 0, "sent": 0, "errors": 0}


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
            if path in self.text_writes:
                value = self.text_writes[path]
                raw = json.dumps(value, ensure_ascii=False) if isinstance(value, dict) else str(value)
                return raw, "running-sha" if path.startswith("running/") else path + "-sha"
            if path.startswith("running/") or path in {f"completed/{job_id}.json", f"results/{job_id}.json"}:
                raise GitHubError("not found")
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

        def write_text_if_absent(self, path, content, message):
            if path not in self.text_writes:
                self.text_writes[path] = json.loads(content) if content.startswith("{") else content
            return {"created": path in self.text_writes}

        def write_text_upsert(self, path, content, message):
            self.write_text(path, content, message)
            return {"content": {"sha": "running-sha" if path.startswith("running/") else path + "-sha"}}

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
            self.text_writes.pop(path, None)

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
    agent.session_id = "test-session"
    agent._task_lock = threading.RLock()
    agent._task_events = {}
    agent._task_metadata = {}
    agent._task_context = threading.local()
    agent.on_task_update = lambda _event: None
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





def test_already_completed_job_discards_duplicate_inbox_and_stale_running_marker():
    job_id = "already-done"
    job_payload = json.dumps({
        "schema": "chat-cloud-job/v2",
        "job_id": job_id,
        "operation": "python",
        "python_code": "raise AssertionError('must not execute')",
    })
    completed_payload = json.dumps({
        "job_id": job_id,
        "status": "completed",
        "source_sha": "source-blob-sha",
    })
    running_payload = json.dumps({
        "job_id": job_id,
        "status": "running",
        "source_sha": "source-blob-sha",
    })

    class FakeGitHub:
        repository = "owner/repo"
        branch = "main"

        def __init__(self):
            self.deletes = []
            self.reads = []

        def read_text(self, path):
            self.reads.append(path)
            if path == f"inbox/{job_id}.json":
                return job_payload, "source-blob-sha"
            if path == f"completed/{job_id}.json":
                return completed_payload, "completed-sha"
            if path == f"running/{job_id}.json":
                return running_payload, "running-sha"
            raise AssertionError(path)

        def delete(self, path, sha, message):
            self.deletes.append((path, sha))

    agent = object.__new__(CloudAgent)
    agent.on_status = lambda _message: None
    github = FakeGitHub()

    agent._process_job({"name": f"{job_id}.json"}, github=github)

    assert github.deletes == [
        (f"inbox/{job_id}.json", "source-blob-sha"),
        (f"running/{job_id}.json", "running-sha"),
    ]
    assert "completed" in " ".join(github.reads)




def test_inbox_job_with_terminal_result_repairs_completion_without_reexecution():
    job_id = "result-only"
    job_payload = json.dumps({
        "schema": "chat-cloud-job/v2",
        "job_id": job_id,
        "operation": "python",
        "python_code": "raise AssertionError('must not execute')",
    })
    result_payload = json.dumps({
        "schema": "chat-cloud-result/v2",
        "job_id": job_id,
        "stream_id": "stream-1",
        "status": "completed",
        "source_sha": "source-sha",
        "finished_at": "2026-11-25T18:00:00Z",
        "output_files": [{"name": "report.txt"}],
    })
    running_payload = json.dumps({
        "job_id": job_id,
        "status": "running",
        "source_sha": "source-sha",
    })

    class FakeGitHub:
        repository = "owner/repo"
        branch = "main"

        def __init__(self):
            self.writes = {}
            self.deletes = []

        def read_text(self, path):
            if path == f"inbox/{job_id}.json":
                return job_payload, "source-sha"
            if path == f"completed/{job_id}.json":
                raise GitHubError("not found")
            if path == f"results/{job_id}.json":
                return result_payload, "result-sha"
            if path == f"running/{job_id}.json":
                return running_payload, "running-sha"
            raise AssertionError(path)

        def write_text_upsert(self, path, content, message):
            self.writes[path] = json.loads(content)
            return {"content": {"sha": path + "-sha"}}

        def delete(self, path, sha, message):
            self.deletes.append(path)

    agent = object.__new__(CloudAgent)
    agent.on_status = lambda _message: None
    github = FakeGitHub()

    agent._process_job({"name": f"{job_id}.json"}, github=github)

    assert github.writes[f"completed/{job_id}.json"]["status"] == "completed"
    assert github.writes[f"completed/{job_id}.json"]["source_sha"] == "source-sha"
    assert github.writes[f"completed/{job_id}.json"]["output_files"] == 1
    assert github.deletes == [f"inbox/{job_id}.json", f"running/{job_id}.json"]


def test_json_task_runner_embeds_json_as_data_not_python_source():
    spec = {"tasks": [{"name": "filesystem.list", "parameters": {"path": "C:/Users/Test/Desktop"}}]}
    code = CloudAgent._build_json_task_runner_code(spec)
    compile(code, "json-task-runner.py", "exec")
    assert "deepseekchat_task_dispatcher" in code
    assert "dispatch_many" in code
    assert "filesystem.list" in code
    assert "exec(" not in code
    assert "eval(" not in code


def test_poll_interval_is_fixed_at_five_seconds(tmp_path, monkeypatch, unlocked_test_vault):
    from app.core.secret_store import protect_secret

    monkeypatch.setattr("app.cloud_agent.agent.JOBS_ROOT", tmp_path / "jobs")
    for configured in (1, 5, 15, 60, 3600, 9000):
        store = ConfigStore(tmp_path / f"config-{configured}.json")
        store.save({"cloud_agent": {
            "token_enc": protect_secret("ghp_" + "x" * 30),
            "repository": "owner/repo", "branch": "main", "poll_seconds": configured,
        }})
        agent = CloudAgent(store)
        assert agent.poll_seconds == 5
        assert agent.github is None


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

    assert normalize_poll_seconds("bad") == 5
    assert normalize_poll_seconds(None) == 5
    assert normalize_poll_seconds(2) == 5
    assert normalize_poll_seconds(15) == 15
    assert normalize_poll_seconds(3600) == 3600
    assert normalize_poll_seconds(4000) == 3600
