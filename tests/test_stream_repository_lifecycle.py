from __future__ import annotations

import pytest

from app.cloud_agent.github_client import GitHubClient, GitHubError


class FakeResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = ''
    def json(self):
        return self._payload


class FakeSession:
    instances = []
    def __init__(self):
        self.headers = {}
        self.calls = []
        self.response_repo = {'id': 1234, 'private': True, 'owner': {'login': 'owner'}}
        FakeSession.instances.append(self)
    def post(self, url, json, timeout):
        self.calls.append(('POST', url, json))
        return FakeResponse(201, {'id': 1234, 'private': True, 'full_name': 'owner/site-workspace', 'default_branch': 'main', 'owner': {'login': 'owner'}})
    def get(self, url, timeout):
        self.calls.append(('GET', url, None))
        return FakeResponse(200, self.response_repo)
    def delete(self, url, timeout):
        self.calls.append(('DELETE', url, None))
        return FakeResponse(204)
    def close(self):
        pass


def test_create_repository_requests_private_repository(monkeypatch):
    FakeSession.instances.clear()
    monkeypatch.setattr('app.cloud_agent.github_client.requests.Session', FakeSession)
    result = GitHubClient.create_private_repository('ghp_' + 'x' * 40, 'site-workspace')
    session = FakeSession.instances[-1]
    assert result['repository'] == 'owner/site-workspace'
    assert result['repository_id'] == 1234
    assert session.calls[0][0] == 'POST'
    assert session.calls[0][2]['private'] is True
    assert session.calls[0][2]['auto_init'] is False


def test_delete_repository_requires_matching_id_owner_and_private_state(monkeypatch):
    FakeSession.instances.clear()
    monkeypatch.setattr('app.cloud_agent.github_client.requests.Session', FakeSession)
    token = 'ghp_' + 'x' * 40
    GitHubClient.delete_app_created_repository(token, 'owner/site-workspace', 1234, 'owner')
    assert [call[0] for call in FakeSession.instances[-1].calls] == ['GET', 'DELETE']


def test_delete_repository_refuses_mismatched_repository_id(monkeypatch):
    FakeSession.instances.clear()
    monkeypatch.setattr('app.cloud_agent.github_client.requests.Session', FakeSession)
    with pytest.raises(GitHubError, match='ID mismatch'):
        GitHubClient.delete_app_created_repository('ghp_' + 'x' * 40, 'owner/site-workspace', 9999, 'owner')
    assert [call[0] for call in FakeSession.instances[-1].calls] == ['GET']


def test_delete_repository_refuses_non_private_repository(monkeypatch):
    FakeSession.instances.clear()
    monkeypatch.setattr('app.cloud_agent.github_client.requests.Session', FakeSession)
    session = FakeSession()
    session.response_repo['private'] = False
    monkeypatch.setattr('app.cloud_agent.github_client.requests.Session', lambda: session)
    with pytest.raises(GitHubError, match='not private'):
        GitHubClient.delete_app_created_repository('ghp_' + 'x' * 40, 'owner/site-workspace', 1234, 'owner')
    assert [call[0] for call in session.calls] == ['GET']
