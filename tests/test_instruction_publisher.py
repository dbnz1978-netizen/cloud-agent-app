from __future__ import annotations

import hashlib
import json
from pathlib import Path

from app.cloud_agent.instruction_publisher import publish_instruction_bundle


DOCS = [
    "CHATGPT_CLOUD_AGENT_PROMPT_RU.md",
    "CLOUD_AGENT_PROTOCOL_RU.md",
    "DB_SAFE_OPERATIONS_RU.md",
    "LARGE_BACKUP_WORKFLOW_RU.md",
    "SANDBOX_CAPABILITIES_RU.md",
    "SECURITY_RULES_RU.md",
    "SITE_PROJECT_CONTEXT_RU.md",
    "CATALOG_AI_WORKFLOW_RU.md",
    "START_HERE.md",
]


class FakeGitHub:
    def __init__(self, files=None):
        self.repository = "other-owner/private-queue"
        self.branch = "work"
        self.files = dict(files or {})
        self.head = "head-1"
        self.commits = []

    def get_recursive_tree(self):
        return self.head, {
            path: {"path": path, "type": "blob", "sha": hashlib.sha1(data).hexdigest()}
            for path, data in self.files.items()
        }

    def read_bytes(self, path, max_bytes=50 * 1024 * 1024):
        data = self.files[path]
        assert len(data) <= max_bytes
        return data

    def commit_tree_changes(self, files, delete_paths, message, *, expected_head_sha=None):
        assert expected_head_sha == self.head
        for path, data in files.items():
            self.files[path] = bytes(data)
        for path in delete_paths:
            self.files.pop(path, None)
        self.head = "head-2"
        self.commits.append((dict(files), list(delete_paths), message))
        return {"commit": self.head, "files": list(files), "deleted": list(delete_paths)}


def _make_bundle(root: Path, version: str = "1.2.2") -> Path:
    root.mkdir(parents=True)
    documents = []
    for name in DOCS:
        data = f"# {name}\nVerified instruction content.\n".encode("utf-8")
        (root / name).write_bytes(data)
        documents.append({
            "path": name,
            "size_bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        })
    manifest = {
        "schema": "cloud-agent-instructions/v1",
        "instruction_version": version,
        "published_at": "2026-11-21T00:00:00Z",
        "source_repository": "dbnz1978-netizen/cloud-agent-app",
        "source_branch": "main",
        "documents": documents,
    }
    (root / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return root


def test_instruction_publisher_preserves_existing_unmanaged_instruction_files(tmp_path):
    import pytest
    from app.cloud_agent.github_client import GitHubError
    from app.updater.instructions import INSTRUCTIONS_DIRECTORY

    old_path = f"{INSTRUCTIONS_DIRECTORY}/START_HERE.md"
    old = b"site project's existing instruction file"
    queue_file = "inbox/keep-this-job.json"
    gh = FakeGitHub({old_path: old, queue_file: b'{"job_id":"keep"}'})
    backup_root = tmp_path / "backups"

    with pytest.raises(GitHubError, match="уже существует или изменён пользователем"):
        publish_instruction_bundle(gh, _make_bundle(tmp_path / "bundle"), backup_root)

    assert gh.files[old_path] == old
    assert gh.files[queue_file] == b'{"job_id":"keep"}'
    assert gh.commits == []
    assert not backup_root.exists()






def test_instruction_publisher_does_not_adopt_identical_existing_document_without_manifest(tmp_path):
    import pytest
    from app.cloud_agent.github_client import GitHubError
    from app.updater.instructions import INSTRUCTIONS_DIRECTORY

    bundle = _make_bundle(tmp_path / "bundle")
    document = bundle / "START_HERE.md"
    relative = f"{INSTRUCTIONS_DIRECTORY}/START_HERE.md"
    old_data = document.read_bytes()
    gh = FakeGitHub({relative: old_data, "index.php": b"<?php echo 'site';"})

    with pytest.raises(GitHubError, match="уже существует или изменён пользователем"):
        publish_instruction_bundle(gh, bundle, tmp_path / "backups")

    assert gh.files[relative] == old_data
    assert gh.files["index.php"] == b"<?php echo 'site';"
    assert gh.commits == []

def test_instruction_publisher_updates_only_files_proven_by_previous_manifest(tmp_path):
    from app.updater.instructions import INSTRUCTIONS_DIRECTORY

    gh = FakeGitHub()
    backup_root = tmp_path / "backups"
    first = publish_instruction_bundle(gh, _make_bundle(tmp_path / "bundle-v1"), backup_root)
    assert first["verified"] is True
    old_data = gh.files[f"{INSTRUCTIONS_DIRECTORY}/START_HERE.md"]

    second_bundle = _make_bundle(tmp_path / "bundle-v2", version="1.2.3")
    revised_document = b"# START_HERE.md\nUpdated verified instruction content.\n"
    (second_bundle / "START_HERE.md").write_bytes(revised_document)
    manifest_path = second_bundle / "manifest.json"
    second_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for item in second_manifest["documents"]:
        if item["path"] == "START_HERE.md":
            item["size_bytes"] = len(revised_document)
            item["sha256"] = hashlib.sha256(revised_document).hexdigest()
    manifest_path.write_text(json.dumps(second_manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    second = publish_instruction_bundle(gh, second_bundle, backup_root)
    assert second["verified"] is True
    assert second["verified_documents"] == 9
    assert second["verified_files"] == 10
    assert second["expected_files"] == 10
    assert second["manifest_verified"] is True
    assert second["instruction_version"] == "1.2.3"
    assert f"{INSTRUCTIONS_DIRECTORY}/START_HERE.md" in second["backed_up"]
    assert gh.files[f"{INSTRUCTIONS_DIRECTORY}/START_HERE.md"] != old_data
    saved = list(backup_root.rglob("START_HERE.md"))
    assert len(saved) == 1 and saved[0].read_bytes() == old_data

def test_instruction_publisher_does_not_create_commit_when_bundle_is_current(tmp_path):
    from app.updater.instructions import INSTRUCTIONS_DIRECTORY

    bundle = _make_bundle(tmp_path / "bundle")
    gh = FakeGitHub()
    publish_instruction_bundle(gh, bundle, tmp_path / "backups")
    gh.commits.clear()

    result = publish_instruction_bundle(gh, bundle, tmp_path / "backups")

    assert result["status"] == "current"
    assert result["verified"] is True
    assert result["verified_documents"] == 9
    assert result["verified_files"] == 10
    assert result["expected_files"] == 10
    assert result["manifest_verified"] is True
    assert result["written"] == []
    assert gh.commits == []


def test_instruction_publisher_refuses_changed_document_hash(tmp_path):
    import pytest
    from app.updater.instructions import InstructionsSyncError

    bundle = _make_bundle(tmp_path / "bundle")
    document = bundle / "START_HERE.md"
    original = document.read_bytes()
    document.write_bytes(b"X" + original[1:])
    gh = FakeGitHub()

    with pytest.raises(InstructionsSyncError, match="SHA-256"):
        publish_instruction_bundle(gh, bundle, tmp_path / "backups")


def test_select_best_instruction_bundle_does_not_let_old_cache_shadow_new_release(tmp_path):
    from app.cloud_agent.instruction_publisher import select_best_instruction_bundle

    cache_root = tmp_path / "instructions_cache"
    old_cache = _make_bundle(cache_root / "versions" / "v1.2.1", version="1.2.1")
    bundled = _make_bundle(tmp_path / "installed" / "bootstrap" / "package" / "CHATGPT_INSTRUCTIONS", version="1.2.2")
    (cache_root / "state.json").write_text(
        json.dumps({"cache_relative_path": "versions/v1.2.1"}), encoding="utf-8"
    )

    selected = select_best_instruction_bundle(cache_root, bundled)

    assert selected == bundled.resolve()


def test_select_best_instruction_bundle_uses_newer_verified_cache_when_release_is_older(tmp_path):
    from app.cloud_agent.instruction_publisher import select_best_instruction_bundle

    cache_root = tmp_path / "instructions_cache"
    new_cache = _make_bundle(cache_root / "versions" / "v1.2.3", version="1.2.3")
    bundled = _make_bundle(tmp_path / "installed" / "bootstrap" / "package" / "CHATGPT_INSTRUCTIONS", version="1.2.2")
    (cache_root / "state.json").write_text(
        json.dumps({"cache_relative_path": "versions/v1.2.3"}), encoding="utf-8"
    )

    selected = select_best_instruction_bundle(cache_root, bundled)

    assert selected == new_cache.resolve()


def test_select_best_instruction_bundle_rejects_same_version_divergence(tmp_path):
    import pytest
    from app.cloud_agent.instruction_publisher import select_best_instruction_bundle
    from app.updater.instructions import InstructionsSyncError

    cache_root = tmp_path / "instructions_cache"
    old_cache = _make_bundle(cache_root / "versions" / "v1.2.2-cache", version="1.2.2")
    bundled = _make_bundle(tmp_path / "installed" / "bootstrap" / "package" / "CHATGPT_INSTRUCTIONS", version="1.2.2")
    old_manifest_path = old_cache / "manifest.json"
    old_manifest = json.loads(old_manifest_path.read_text(encoding="utf-8"))
    old_manifest["published_at"] = "2026-11-22T00:00:00Z"
    old_manifest_path.write_text(json.dumps(old_manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (cache_root / "state.json").write_text(
        json.dumps({"cache_relative_path": "versions/v1.2.2-cache"}), encoding="utf-8"
    )

    with pytest.raises(InstructionsSyncError, match="одинаковой версией"):
        select_best_instruction_bundle(cache_root, bundled)



def test_instruction_publisher_refuses_readiness_when_remote_file_is_missing(tmp_path):
    import pytest
    from app.cloud_agent.github_client import GitHubError
    from app.updater.instructions import INSTRUCTIONS_DIRECTORY

    missing_path = f"{INSTRUCTIONS_DIRECTORY}/START_HERE.md"

    class MissingAfterCommitGitHub(FakeGitHub):
        def get_recursive_tree(self):
            head, tree = super().get_recursive_tree()
            if head == "head-2":
                tree.pop(missing_path, None)
            return head, tree

    gh = MissingAfterCommitGitHub()
    with pytest.raises(GitHubError, match="не подтвердил наличие"):
        publish_instruction_bundle(gh, _make_bundle(tmp_path / "bundle"), tmp_path / "backups")



def test_instruction_retry_delay_uses_bounded_exponential_backoff():
    from app.cloud_agent.instruction_publisher import instruction_retry_delay_ms

    assert instruction_retry_delay_ms(1) == 15 * 60 * 1000
    assert instruction_retry_delay_ms(2) == 30 * 60 * 1000
    assert instruction_retry_delay_ms(3) == 60 * 60 * 1000
    assert instruction_retry_delay_ms(6) == 6 * 60 * 60 * 1000
    assert instruction_retry_delay_ms(20) == 6 * 60 * 60 * 1000


def test_instruction_publisher_can_retry_only_the_selected_stream(tmp_path, monkeypatch):
    import app.cloud_agent.instruction_publisher as publisher_module

    class FakeStreamGitHub(FakeGitHub):
        opened_repositories = []

        def __init__(self, token, repository, branch):
            super().__init__()
            self.repository = repository
            self.branch = branch
            self.__class__.opened_repositories.append(repository)

        def verify(self):
            return {"private": True, "can_write": True, "default_branch": self.branch}

        def close(self):
            return None

    streams = [
        {"id": "stream_a", "repository": "owner/queue-a", "branch": "main", "token": "token-a"},
        {"id": "stream_b", "repository": "owner/queue-b", "branch": "stable", "token": "token-b"},
    ]
    monkeypatch.setattr(publisher_module, "GitHubClient", FakeStreamGitHub)
    monkeypatch.setattr(publisher_module, "resolve_runtime_streams", lambda cloud, token: streams)
    FakeStreamGitHub.opened_repositories.clear()

    result = publisher_module.publish_instructions_to_streams(
        _make_bundle(tmp_path / "bundle"), {}, tmp_path / "backups",
        stream_ids=["stream_b"],
    )

    assert FakeStreamGitHub.opened_repositories == ["owner/queue-b"]
    assert result["scope_all"] is False
    assert result["requested_stream_ids"] == ["stream_b"]
    assert len(result["results"]) == 1
    row = result["results"][0]
    assert row["stream_id"] == "stream_b"
    assert row["verified"] is True
    assert row["verified_documents"] == 9
    assert row["verified_files"] == 10
    assert row["manifest_verified"] is True


def test_instruction_publisher_reports_missing_selected_stream_without_touching_other_repositories(
    tmp_path, monkeypatch
):
    import app.cloud_agent.instruction_publisher as publisher_module

    class UnexpectedGitHub:
        def __init__(self, *args, **kwargs):
            raise AssertionError("No repository should be opened for a missing stream")

    monkeypatch.setattr(publisher_module, "GitHubClient", UnexpectedGitHub)
    monkeypatch.setattr(
        publisher_module, "resolve_runtime_streams",
        lambda cloud, token: [{"id": "stream_a", "repository": "owner/queue-a", "branch": "main", "token": "token-a"}],
    )

    result = publisher_module.publish_instructions_to_streams(
        _make_bundle(tmp_path / "bundle"), {}, tmp_path / "backups",
        stream_ids=["deleted_stream"],
    )

    assert result["scope_all"] is False
    assert result["requested_stream_ids"] == ["deleted_stream"]
    assert result["failed"] == 1
    assert result["results"][0]["stream_id"] == "deleted_stream"
    assert result["results"][0]["verified"] is False
