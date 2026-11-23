from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from app.cloud_agent.repository_sync import (
    MANIFEST_PATH,
    RepositorySynchronizer,
    is_protected_runtime_repository,
)
from app.cloud_agent.github_client import GitHubError


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FakeGitHub:
    def __init__(self, files=None, repository="owner/repo", branch="main"):
        self.files = dict(files or {})
        self.repository = repository
        self.branch = branch
        self.head = 1
        self.commits = []
        self.extra_tree_entries = {}

    def get_branch_head(self):
        return str(self.head)

    def get_recursive_tree(self):
        tree = {
            path: {"path": path, "type": "blob", "sha": digest(data)}
            for path, data in self.files.items()
        }
        tree.update(self.extra_tree_entries)
        return self.get_branch_head(), tree

    def read_bytes(self, path, max_bytes=50 * 1024 * 1024):
        data = self.files[path]
        if len(data) > max_bytes:
            raise ValueError("too big")
        return data

    def commit_tree_changes(self, files, delete_paths, message, *, expected_head_sha=None):
        if expected_head_sha is not None and str(self.head) != expected_head_sha:
            raise GitHubError("stale branch")
        for path, data in files.items():
            self.files[path] = bytes(data)
        for path in delete_paths:
            self.files.pop(path, None)
        self.head += 1
        self.commits.append({"message": message, "files": dict(files), "deleted": list(delete_paths)})
        return {"commit": f"commit-{self.head}", "files": list(files), "deleted": list(delete_paths)}


def make_package(root: Path, files: dict[str, bytes]) -> Path:
    for path, data in files.items():
        target = root / Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return root


def make_sync(tmp_path, gh, files):
    package = make_package(tmp_path / "package", files)
    backup = tmp_path / "backups"
    return RepositorySynchronizer(gh, package, backup), package, backup


def test_first_attachment_preserves_existing_user_files_and_adds_missing_package_files(tmp_path):
    local = {
        "README.md": b"local readme\n",
        "templates/START_HERE.md": b"instructions\n",
        "examples/job.json": b"{}\n",
    }
    remote = {
        "README.md": b"site project readme and work notes\n",
        "templates/START_HERE.md": b"instructions\n",
    }
    gh = FakeGitHub(remote)
    sync, _package, backup = make_sync(tmp_path, gh, local)

    plan = sync.preview()
    assert plan.additions == ["examples/job.json"]
    assert plan.updates == []
    assert plan.conflicts == []
    assert plan.backup_remote_paths == []
    result = sync.apply(plan)

    assert gh.files["README.md"] == b"site project readme and work notes\n"
    assert gh.files["examples/job.json"] == b"{}\n"
    manifest = json.loads(gh.files[MANIFEST_PATH])
    assert manifest["managed_files"] == {
        "templates/START_HERE.md": digest(b"instructions\n"),
        "examples/job.json": digest(b"{}\n"),
    }
    assert "README.md" in manifest["ignored_files"]
    assert result["preserved_remote"] == ["README.md"]
    assert result["unresolved_conflicts"] == []
    assert result["backed_up_remote"] == []
    assert list(backup.rglob("README.md")) == []


def test_future_template_updates_never_overwrite_ignored_user_file(tmp_path):
    remote_text = b"website project README\n"
    sync, package, _backup = make_sync(
        tmp_path,
        FakeGitHub({"README.md": remote_text}),
        {"README.md": b"bootstrap README\n", "docs/AGENT.md": b"v1\n"},
    )
    sync.apply(sync.preview())

    (package / "README.md").write_bytes(b"updated local template\n")
    (package / "docs" / "AGENT.md").write_bytes(b"v2\n")
    plan = sync.preview()
    assert "README.md" not in plan.updates
    assert "docs/AGENT.md" in plan.updates
    result = sync.apply(plan)

    assert sync.github.files["README.md"] == remote_text
    assert sync.github.files["docs/AGENT.md"] == b"v2\n"
    assert "README.md" in result["preserved_remote"]


def test_local_change_is_published_when_remote_is_at_baseline(tmp_path):
    initial = b"v1\n"
    gh = FakeGitHub({"prompts/main.md": initial})
    package = make_package(tmp_path / "package", {"prompts/main.md": initial})
    sync = RepositorySynchronizer(gh, package, tmp_path / "backups")
    sync.apply(sync.preview())  # Establish baseline.
    (package / "prompts/main.md").write_bytes(b"v2 local\n")

    plan = sync.preview()
    assert plan.updates == ["prompts/main.md"]
    sync.apply(plan)
    assert gh.files["prompts/main.md"] == b"v2 local\n"
    second = sync.preview()
    assert second.writes == {}
    assert second.conflicts == []


def test_remote_only_change_is_reported_and_never_overwritten_by_default(tmp_path):
    base = b"base\n"
    gh = FakeGitHub({"prompts/main.md": base})
    package = make_package(tmp_path / "package", {"prompts/main.md": base})
    sync = RepositorySynchronizer(gh, package, tmp_path / "backups")
    sync.apply(sync.preview())
    gh.files["prompts/main.md"] = b"edited on GitHub\n"
    gh.head += 1

    plan = sync.preview()
    assert plan.conflicts[0]["reason"] == "remote_only_change"
    sync.apply(plan)
    assert gh.files["prompts/main.md"] == b"edited on GitHub\n"
    assert (package / "prompts/main.md").read_bytes() == base


def test_divergent_changes_publish_local_and_backup_remote_automatically(tmp_path):
    base = b"base\n"
    gh = FakeGitHub({"prompts/main.md": base})
    package = make_package(tmp_path / "package", {"prompts/main.md": base})
    backup_root = tmp_path / "backups"
    sync = RepositorySynchronizer(gh, package, backup_root)
    sync.apply(sync.preview())
    (package / "prompts/main.md").write_bytes(b"local edit\n")
    gh.files["prompts/main.md"] = b"remote edit\n"
    gh.head += 1

    plan = sync.preview()
    assert plan.conflicts == []
    assert plan.updates == ["prompts/main.md"]
    assert plan.backup_remote_paths == ["prompts/main.md"]
    result = sync.apply(plan)
    assert gh.files["prompts/main.md"] == b"local edit\n"
    assert result["backed_up_remote"] == ["prompts/main.md"]
    backups = list(backup_root.rglob("main.md"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == b"remote edit\n"


def test_take_remote_makes_backup_before_replacing_local_package(tmp_path):
    base = b"base\n"
    gh = FakeGitHub({"prompts/main.md": base})
    package = make_package(tmp_path / "package", {"prompts/main.md": base})
    backup_root = tmp_path / "backups"
    sync = RepositorySynchronizer(gh, package, backup_root)
    sync.apply(sync.preview())
    gh.files["prompts/main.md"] = b"remote edit\n"
    gh.head += 1

    plan = sync.preview()
    assert plan.conflicts[0]["reason"] == "remote_only_change"
    sync.apply(plan, conflict_resolutions={"prompts/main.md": "take_remote"})
    assert (package / "prompts/main.md").read_bytes() == b"remote edit\n"
    backups = list(backup_root.rglob("main.md"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == base


def test_local_deletion_requires_explicit_confirmation(tmp_path):
    base = b"prompt\n"
    gh = FakeGitHub({"prompts/old.md": base})
    package = make_package(tmp_path / "package", {"prompts/old.md": base})
    sync = RepositorySynchronizer(gh, package, tmp_path / "backups")
    sync.apply(sync.preview())
    (package / "prompts/old.md").unlink()

    plan = sync.preview()
    assert plan.pending_deletes == ["prompts/old.md"]
    sync.apply(plan, allow_deletes=False)
    assert gh.files["prompts/old.md"] == base

    plan = sync.preview()
    sync.apply(plan, allow_deletes=True)
    assert "prompts/old.md" not in gh.files
    assert "prompts/old.md" not in json.loads(gh.files[MANIFEST_PATH])["managed_files"]


def test_stale_plan_is_rejected(tmp_path):
    gh = FakeGitHub()
    sync, _package, _backup = make_sync(tmp_path, gh, {"a.txt": b"hello"})
    plan = sync.preview()
    gh.files["unrelated.txt"] = b"remote change"
    gh.head += 1
    with pytest.raises(GitHubError, match="branch changed"):
        sync.apply(plan)


def test_unmanaged_remote_file_is_never_deleted(tmp_path):
    gh = FakeGitHub({"user/data.txt": b"keep"})
    sync, _package, _backup = make_sync(tmp_path, gh, {"instructions/start.md": b"ready"})
    sync.apply(sync.preview())
    assert gh.files["user/data.txt"] == b"keep"


def test_remote_only_conflict_is_remembered_and_later_local_edit_publishes(tmp_path):
    base = b"base readme\n"
    gh = FakeGitHub({"README.md": base})
    sync, package, backup = make_sync(tmp_path, gh, {"README.md": base})
    sync.apply(sync.preview())

    gh.files["README.md"] = b"user readme\n"
    gh.head += 1
    plan = sync.preview()
    assert len(plan.conflicts) == 1
    assert plan.conflicts[0]["reason"] == "remote_only_change"
    result = sync.apply(plan)  # Default is preserve GitHub.
    assert result["unresolved_conflicts"] == ["README.md"]

    quiet = sync.preview()
    assert quiet.conflicts == []
    assert "README.md" in quiet.unchanged

    (package / "README.md").write_bytes(b"new local edit\n")
    changed = sync.preview()
    assert changed.conflicts == []
    assert changed.writes["README.md"] == b"new local edit\n"
    assert changed.backup_remote_paths == ["README.md"]
    sync.apply(changed)
    assert gh.files["README.md"] == b"new local edit\n"
    backups = list(backup.rglob("README.md"))
    assert backups and backups[-1].read_bytes() == b"user readme\n"


def test_take_local_delete_conflict_requires_explicit_confirmation(tmp_path):
    base = b"baseline"
    gh = FakeGitHub({"prompts/main.md": base})
    package = make_package(tmp_path / "package", {"prompts/main.md": base})
    sync = RepositorySynchronizer(gh, package, tmp_path / "backups")
    sync.apply(sync.preview())
    (package / "prompts/main.md").unlink()
    gh.files["prompts/main.md"] = b"remote edit"
    gh.head += 1
    plan = sync.preview()
    assert plan.conflicts[0]["reason"] == "local_deleted_remote_changed"
    with pytest.raises(ValueError, match="Explicit deletion confirmation"):
        sync.apply(plan, conflict_resolutions={"prompts/main.md": "take_local"})
    assert gh.files["prompts/main.md"] == b"remote edit"

    sync.apply(
        sync.preview(), allow_conflict_deletes=True,
        conflict_resolutions={"prompts/main.md": "take_local"},
    )
    assert "prompts/main.md" not in gh.files


def test_take_remote_delete_conflict_requires_explicit_confirmation(tmp_path):
    base = b"baseline"
    gh = FakeGitHub({"prompts/main.md": base})
    package = make_package(tmp_path / "package", {"prompts/main.md": base})
    sync = RepositorySynchronizer(gh, package, tmp_path / "backups")
    sync.apply(sync.preview())
    (package / "prompts/main.md").write_bytes(b"local edit")
    gh.files.pop("prompts/main.md")
    gh.head += 1
    plan = sync.preview()
    assert plan.conflicts == []
    assert plan.writes["prompts/main.md"] == b"local edit"
    sync.apply(plan)
    assert gh.files["prompts/main.md"] == b"local edit"
    assert (package / "prompts/main.md").read_bytes() == b"local edit"


def test_github_client_initializes_empty_repository_through_contents_api_before_git_data_api():
    from app.cloud_agent.github_client import GitHubClient

    client = GitHubClient("x" * 24, "owner/empty-repo", "main")
    calls = []
    current_head = ""

    def fake_request(method, path="", **kwargs):
        nonlocal current_head
        calls.append((method, path, kwargs))
        if method == "GET" and path == "git/ref/heads/main":
            if not current_head:
                raise GitHubError("GitHub HTTP 409: Git Repository is empty.")
            return {"object": {"sha": current_head}}
        if method == "GET" and not path:
            return {"size": 0, "default_branch": "main"}
        if method == "PUT" and path == "README.md":
            assert kwargs["json"]["branch"] == "main"
            assert kwargs["json"]["content"] == "cmVhZHk="
            current_head = "initial-commit"
            return {"commit": {"sha": current_head}}
        if method == "GET" and path == "git/commits/initial-commit":
            return {"tree": {"sha": "initial-tree"}}
        if method == "POST" and path == "git/blobs":
            return {"sha": "blob-sha"}
        if method == "POST" and path == "git/trees":
            assert kwargs["json"]["base_tree"] == "initial-tree"
            return {"sha": "tree-sha"}
        if method == "POST" and path == "git/commits":
            assert kwargs["json"]["parents"] == ["initial-commit"]
            return {"sha": "final-commit"}
        if method == "PATCH" and path == "git/refs/heads/main":
            assert kwargs["json"]["sha"] == "final-commit"
            current_head = "final-commit"
            return {"ref": "refs/heads/main"}
        raise AssertionError((method, path, kwargs))

    client._request = fake_request
    try:
        head, tree = client.get_recursive_tree()
        assert head == "" and tree == {}
        result = client.commit_tree_changes(
            {"README.md": b"ready", "templates/START_HERE.md": b"start"},
            [], "Initialize Cloud Agent", expected_head_sha="",
        )
        assert result == {
            "commit": "final-commit",
            "files": ["README.md", "templates/START_HERE.md"],
            "deleted": [],
        }
        assert any(method == "PUT" and path == "README.md" for method, path, _kwargs in calls)
        assert not any(method == "POST" and path == "git/refs" for method, path, _kwargs in calls)
    finally:
        client.close()


def test_github_client_does_not_treat_empty_repo_409_as_empty_when_repository_has_content():
    from app.cloud_agent.github_client import GitHubClient

    client = GitHubClient("x" * 24, "owner/not-empty-repo", "main")

    def fake_request(method, path="", **kwargs):
        if method == "GET" and path == "git/ref/heads/main":
            raise GitHubError("GitHub HTTP 409: Git Repository is empty.")
        if method == "GET" and not path:
            return {"size": 12, "default_branch": "main"}
        raise AssertionError((method, path, kwargs))

    client._request = fake_request
    try:
        with pytest.raises(GitHubError, match="GitHub HTTP 409: Git Repository is empty"):
            client.get_branch_head()
    finally:
        client.close()


def test_directory_file_path_collision_is_manual_and_never_overwritten(tmp_path):
    gh = FakeGitHub()
    gh.extra_tree_entries["prompts"] = {"path": "prompts", "type": "tree", "sha": "tree-sha"}
    sync, _package, _backup = make_sync(tmp_path, gh, {"prompts": b"this would be a file"})
    plan = sync.preview()
    assert plan.conflicts[0]["manual_only"] is True
    assert plan.writes == {}
    result = sync.apply(plan, conflict_resolutions={"prompts": "take_local"})
    assert "prompts" in result["unresolved_conflicts"]
    assert "prompts" not in gh.files


def test_remote_file_blocking_local_directory_is_manual(tmp_path):
    gh = FakeGitHub({"prompts": b"remote file"})
    sync, _package, _backup = make_sync(tmp_path, gh, {"prompts/local.md": b"local file"})
    plan = sync.preview()
    assert plan.conflicts[0]["manual_only"] is True
    assert plan.writes == {}
    sync.apply(plan, conflict_resolutions={"prompts/local.md": "take_local"})
    assert gh.files["prompts"] == b"remote file"
    assert "prompts/local.md" not in gh.files

def test_prompt_sync_is_blocked_for_protected_runtime_queue_repository(tmp_path):
    repository = "DBNZ1978-NETIZEN/CHATGPT-CLOUD-AGENT"
    gh = FakeGitHub(repository=repository)
    sync, _package, _backup = make_sync(tmp_path, gh, {"CHATGPT_INSTRUCTIONS/START_HERE.md": b"instructions"})

    with pytest.raises(GitHubError, match="protected Cloud Agent runtime queue repository"):
        sync.preview()

    assert gh.files == {}
    assert gh.commits == []


def test_prompt_sync_apply_is_also_blocked_for_protected_runtime_queue_repository(tmp_path):
    gh = FakeGitHub(repository="owner/content-repository")
    sync, _package, _backup = make_sync(tmp_path, gh, {"prompts/main.md": b"prompt"})
    plan = sync.preview()
    gh.repository = "dbnz1978-netizen/chatgpt-cloud-agent"

    with pytest.raises(GitHubError, match="protected Cloud Agent runtime queue repository"):
        sync.apply(plan)

    assert gh.files == {}
    assert gh.commits == []


def test_general_package_sync_never_manages_app_published_chatgpt_instructions(tmp_path):
    old_instruction = b"published by the dedicated instruction publisher\\n"
    root_manifest = {
        "schema": "cloud-agent-manifest/v1",
        "managed_files": {
            "CHATGPT_INSTRUCTIONS/START_HERE.md": digest(old_instruction),
        },
        "ignored_files": {},
    }
    gh = FakeGitHub({
        "CHATGPT_INSTRUCTIONS/START_HERE.md": old_instruction,
        MANIFEST_PATH: json.dumps(root_manifest).encode("utf-8"),
    })
    sync, _package, _backup = make_sync(tmp_path, gh, {
        "README.md": b"regular bootstrap asset\\n",
        "CHATGPT_INSTRUCTIONS/START_HERE.md": b"stale app-local prompt\\n",
    })

    plan = sync.preview()
    assert "CHATGPT_INSTRUCTIONS/START_HERE.md" not in plan.local_data
    assert "CHATGPT_INSTRUCTIONS/START_HERE.md" not in plan.pending_deletes
    assert "CHATGPT_INSTRUCTIONS/START_HERE.md" not in plan.writes

    sync.apply(plan, allow_deletes=True)

    assert gh.files["CHATGPT_INSTRUCTIONS/START_HERE.md"] == old_instruction
    updated_manifest = json.loads(gh.files[MANIFEST_PATH])
    assert "CHATGPT_INSTRUCTIONS/START_HERE.md" not in updated_manifest["managed_files"]

def test_protected_runtime_queue_is_detected_without_changing_repository_name():
    assert is_protected_runtime_repository("dbnz1978-netizen/chatgpt-cloud-agent")
    assert is_protected_runtime_repository(" DBNZ1978-NETIZEN/CHATGPT-CLOUD-AGENT ")
    assert not is_protected_runtime_repository("dbnz1978-netizen/cloud-agent-app")
    assert not is_protected_runtime_repository("owner/working-files")
