from __future__ import annotations

from contextlib import nullcontext

from app.cloud_agent import repository_sync


class FakeClient:
    def __init__(self, token, repository, branch):
        self.token = token
        self.repository = repository
        self.branch = branch
        self.closed = False
    def verify(self):
        return {'private': True, 'can_write': True, 'default_branch': 'trunk'}
    def close(self):
        self.closed = True


class FakeSynchronizer:
    def __init__(self, client, package_root, backup_root):
        self.client = client
    def preview(self):
        return object()
    def apply(self, plan, *, allow_deletes):
        assert allow_deletes is False
        return {'commit': 'commit-sha', 'written': ['README.md'], 'backed_up_remote': [], 'unresolved_conflicts': [], 'pending_deletions': []}


def test_workspace_sync_visits_every_unique_stream_repository(monkeypatch, tmp_path):
    streams = [
        {'id': 'main', 'repository': 'owner/custom-primary-queue', 'branch': 'main', 'token': 'x' * 40},
        {'id': 'same_as_primary', 'repository': 'owner/custom-primary-queue', 'branch': 'main', 'token': 'q' * 40},
        {'id': 'site_a', 'repository': 'owner/site-a', 'branch': '', 'token': 'a' * 40},
        {'id': 'site_b', 'repository': 'owner/site-a', 'branch': '', 'token': 'b' * 40},
    ]
    monkeypatch.setattr('app.cloud_agent.streams.resolve_runtime_streams', lambda config, token: streams)
    monkeypatch.setattr(repository_sync, 'GitHubClient', FakeClient)
    monkeypatch.setattr(repository_sync, 'RepositorySynchronizer', FakeSynchronizer)
    monkeypatch.setattr('app.cloud_agent.repository_locks.repository_write_lock', lambda *args: nullcontext())
    result = repository_sync.sync_workspace_to_streams({}, '', tmp_path, tmp_path / 'backups')
    assert result['total'] == 2
    assert result['published'] == 2
    by_repo = {item['repository']: item for item in result['results']}
    assert by_repo['owner/custom-primary-queue']['branch'] == 'main'
    assert by_repo['owner/site-a']['branch'] == 'trunk'


def test_workspace_sync_reports_token_and_permission_errors(monkeypatch, tmp_path):
    streams = [{'id': 'site_a', 'repository': 'owner/site-a', 'branch': 'main', 'token': ''}]
    monkeypatch.setattr('app.cloud_agent.streams.resolve_runtime_streams', lambda config, token: streams)
    result = repository_sync.sync_workspace_to_streams({}, '', tmp_path, tmp_path / 'backups')
    assert result['failed'] == 1
    assert result['results'][0]['status'] == 'error'
    assert 'No GitHub token' in result['results'][0]['error']
