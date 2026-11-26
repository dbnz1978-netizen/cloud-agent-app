import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QToolButton

from app.cloud_agent.agent import CloudAgent, GitHubError, _CombinedStopSignal
from app.ui.task_overview import ActiveTasksTable, FadeTextLabel


def _app():
    return QApplication.instance() or QApplication([])


def test_live_table_adds_queue_running_transfer_and_removes_confirmed_completion():
    _app()
    table = ActiveTasksTable()
    common = {
        "stream_id": "stream_one",
        "stream_name": "Сайт",
        "repository": "owner/site",
        "branch": "main",
        "job_id": "job_one",
        "title": "Изменение главной страницы",
    }

    table.apply_event({**common, "event": "queued", "state": "queued", "stage": "Ожидает исполнителя"})
    assert table.table.rowCount() == 1
    assert table.counts() == {"active": 1, "queued": 1, "running": 0, "attention": 0}

    table.apply_event({**common, "event": "started", "state": "running", "local_active": True})
    assert table.counts()["running"] == 1

    table.apply_event({
        **common, "event": "progress", "state": "downloading",
        "direction": "download", "current_bytes": 1_572_864,
        "total_bytes": 3_145_728, "detail": "Файл 1/2 · page.png",
        "local_active": True,
    })
    record = table._tasks["stream_one::job_one"]
    assert record["state"] == "downloading"
    assert record["current_bytes"] == 1_572_864
    assert table.counts()["running"] == 1

    table.apply_event({**common, "event": "completed", "state": "completed"})
    assert table.table.rowCount() == 0
    assert table.counts()["active"] == 0
    assert not table.empty_label.isHidden()
    table.close()


def test_stale_running_task_becomes_attention_without_disappearing():
    _app()
    table = ActiveTasksTable()
    table.apply_event({
        "event": "started", "stream_id": "stream_a", "stream_name": "Сайт",
        "repository": "owner/site", "branch": "main", "job_id": "job_a",
        "title": "Синхронизация", "state": "running", "local_active": True,
    })
    table._tasks["stream_a::job_a"]["last_activity_monotonic"] = time.monotonic() - 100
    assert table.counts()["attention"] == 1
    assert table.table.rowCount() == 1
    table.tick()
    assert table.table.cellWidget(0, 2).property("taskEffectiveState") == "attention"
    table.close()


def test_repeated_queue_poll_does_not_downgrade_a_running_task():
    _app()
    table = ActiveTasksTable()
    task = {
        "stream_id": "stream_a", "stream_name": "Сайт",
        "repository": "owner/site", "branch": "main",
        "job_id": "job_a", "title": "Синхронизация",
    }
    table.apply_event({**task, "event": "started", "state": "running", "local_active": True})
    table.apply_event({**task, "event": "queued", "state": "queued", "stage": "Ожидает исполнителя"})
    assert table._tasks["stream_a::job_a"]["state"] == "running"
    assert table.counts()["running"] == 1
    table.close()


def test_transfer_format_is_always_megabytes():
    assert ActiveTasksTable._format_bytes(1_572_864) == "1,50 МБ"


def test_cancel_task_only_sets_the_selected_stream_job_event():
    agent = CloudAgent.__new__(CloudAgent)
    agent._task_lock = threading.RLock()
    first = threading.Event()
    second = threading.Event()
    agent._task_events = {
        ("stream_a", "job_a"): first,
        ("stream_b", "job_b"): second,
    }
    agent._task_metadata = {
        ("stream_a", "job_a"): {"stream": {"id": "stream_a", "name": "Поток A"}},
        ("stream_b", "job_b"): {"stream": {"id": "stream_b", "name": "Поток B"}},
    }
    agent.session_id = "test-session"
    updates = []
    agent.on_task_update = updates.append

    assert agent.cancel_task("stream_a", "job_a") is True
    assert first.is_set()
    assert not second.is_set()
    assert updates[-1]["event"] == "cancel_requested"
    assert updates[-1]["stream_id"] == "stream_a"
    assert updates[-1]["job_id"] == "job_a"
    assert agent.cancel_task("stream_missing", "job_missing") is False


def test_progress_events_keep_stream_and_job_identity_separate():
    agent = CloudAgent.__new__(CloudAgent)
    agent.on_progress = lambda *_args: None
    agent.on_task_update = lambda event: events.append(event)
    agent.stop_event = threading.Event()
    agent._task_context = threading.local()
    agent.session_id = "test-session"
    events = []
    first_cancel = threading.Event()
    second_cancel = threading.Event()

    agent._task_context.data = {
        "stream": {"id": "stream_a", "name": "Поток A", "repository": "owner/a", "branch": "main"},
        "job_id": "job_a", "cancel_event": first_cancel,
    }
    agent._progress("Получение входных файлов", 1_048_576, 2_097_152, "Файл 1/2")
    agent._task_context.data = {
        "stream": {"id": "stream_b", "name": "Поток B", "repository": "owner/b", "branch": "main"},
        "job_id": "job_b", "cancel_event": second_cancel,
    }
    agent._progress("Передача результатов в хранилище", 524_288, 1_048_576, "Файл 1/1")

    assert [(event["stream_id"], event["job_id"]) for event in events] == [
        ("stream_a", "job_a"), ("stream_b", "job_b"),
    ]
    assert events[0]["direction"] == "download"
    assert events[1]["direction"] == "upload"


def test_overview_uses_live_tasks_and_has_no_pause_or_restart_button():
    root = Path(__file__).resolve().parents[1]
    source = (root / "app" / "main.py").read_text(encoding="utf-8")
    overview = source.split("def _build_overview_page", 1)[1].split("def _build_streams_page", 1)[0]
    assert "ActiveTasksTable(theme=self.theme)" in overview
    assert "task_update.connect(self._on_task_update)" in source
    assert "Скачать обновлятор для хостинга" in overview
    assert "Открыть журнал" in overview
    assert "Управление потоками" in overview
    assert "pause_button" not in overview
    assert "restart_button" not in overview


def test_application_shutdown_and_individual_task_cancel_are_distinguishable():
    shutdown = threading.Event()
    cancel_one = threading.Event()
    signal = _CombinedStopSignal(shutdown, cancel_one)

    assert not signal.is_set()
    assert not signal.is_task_cancelled()

    shutdown.set()
    assert signal.is_set()
    assert not signal.is_task_cancelled()

    cancel_one.set()
    assert signal.is_set()
    assert signal.is_task_cancelled()


def test_queue_delete_refuses_to_remove_a_job_with_running_marker(monkeypatch):
    from app.cloud_agent import agent as agent_module

    class FakeClient:
        def __init__(self):
            self.files = {
                "inbox/job_a.json": ('{"job_id":"job_a","stream_id":"stream_a"}', "inbox-sha"),
                "running/job_a.json": ('{"job_id":"job_a","status":"running"}', "running-sha"),
            }
            self.deleted = []

        def read_text(self, path):
            if path not in self.files:
                raise GitHubError(f"GitHub HTTP 404: {path} not found")
            return self.files[path]

        def delete(self, path, sha, message):
            self.deleted.append(path)
            self.files.pop(path, None)

        def close(self):
            pass

    client = FakeClient()
    monkeypatch.setattr(agent_module, "GitHubClient", lambda *_args, **_kwargs: client)
    agent = CloudAgent.__new__(CloudAgent)
    agent.streams = [{
        "id": "stream_a", "token": "x" * 24,
        "repository": "owner/site", "branch": "main",
    }]
    agent.on_task_update = lambda _event: None
    agent.session_id = "test-session"
    monkeypatch.setattr(agent, "_remove_retry_cache", lambda *_args: None)

    import pytest
    with pytest.raises(RuntimeError, match="маркер выполнения"):
        agent.remove_queued_task("stream_a", "job_a")

    assert "inbox/job_a.json" in client.files
    assert client.deleted == []


def test_cancelled_terminal_markers_are_recognized_as_terminal():
    class FakeClient:
        def read_text(self, path):
            return ('{"job_id":"job_a","status":"cancelled"}', "sha")

    agent = CloudAgent.__new__(CloudAgent)
    assert agent._read_terminal_completion(FakeClient(), "job_a")["status"] == "cancelled"
    assert agent._read_terminal_result(FakeClient(), "job_a")["status"] == "cancelled"


def test_orphan_reset_records_terminal_state_before_removing_running_marker(monkeypatch):
    from app.cloud_agent import agent as agent_module

    class FakeClient:
        def __init__(self):
            self.files = {
                "running/job_a.json": (
                    '{"job_id":"job_a","worker_session_id":"old-session","status":"running"}',
                    "running-sha",
                )
            }

        def read_text(self, path):
            if path not in self.files:
                raise GitHubError(f"GitHub HTTP 404: {path} not found")
            return self.files[path]

        def write_text_if_absent(self, path, content, message):
            if path not in self.files:
                self.files[path] = (content, f"sha-{path}")
            return {"created": path in self.files}

        def delete(self, path, sha, message):
            assert self.files[path][1] == sha
            self.files.pop(path)

        def close(self):
            pass

    client = FakeClient()
    monkeypatch.setattr(agent_module, "GitHubClient", lambda *_args, **_kwargs: client)
    agent = CloudAgent.__new__(CloudAgent)
    agent.streams = [{
        "id": "stream_a", "name": "Поток A", "token": "x" * 24,
        "repository": "owner/site", "branch": "main",
    }]
    agent._task_events = {}
    agent.session_id = "current-session"
    updates = []
    agent.on_task_update = updates.append
    monkeypatch.setattr(agent, "_retry_cache_path", lambda *_args: Path("/not-existing-retry-cache.json"))

    result = agent.reset_orphan_task("stream_a", "job_a")

    assert result["status"] == "cancelled"
    assert "running/job_a.json" not in client.files
    assert "results/job_a.json" in client.files
    assert "completed/job_a.json" in client.files
    assert json.loads(client.files["completed/job_a.json"][0])["status"] == "cancelled"
    assert updates[-1]["event"] == "cancelled"


def test_orphan_reset_refuses_a_running_marker_owned_by_current_session(monkeypatch):
    from app.cloud_agent import agent as agent_module
    import pytest

    class FakeClient:
        def __init__(self):
            self.files = {
                "running/job_a.json": (
                    '{"job_id":"job_a","worker_session_id":"current-session","status":"running"}',
                    "running-sha",
                )
            }

        def read_text(self, path):
            if path not in self.files:
                raise GitHubError(f"GitHub HTTP 404: {path} not found")
            return self.files[path]

        def close(self):
            pass

    client = FakeClient()
    monkeypatch.setattr(agent_module, "GitHubClient", lambda *_args, **_kwargs: client)
    agent = CloudAgent.__new__(CloudAgent)
    agent.streams = [{
        "id": "stream_a", "token": "x" * 24,
        "repository": "owner/site", "branch": "main",
    }]
    agent._task_events = {}
    agent.session_id = "current-session"

    with pytest.raises(RuntimeError, match="текущей сессии"):
        agent.reset_orphan_task("stream_a", "job_a")
    assert set(client.files) == {"running/job_a.json"}


def test_orphan_reset_can_resume_a_partial_recovery(monkeypatch):
    from app.cloud_agent import agent as agent_module

    recovery_id = "recovery-123"
    result = {
        "job_id": "job_a", "status": "cancelled",
        "error": "Зависший маркер сброшен пользователем после проверки старой сессии Cloud Agent.",
        "recovery_id": recovery_id,
    }

    class FakeClient:
        def __init__(self):
            self.files = {
                "running/job_a.json": (
                    '{"job_id":"job_a","worker_session_id":"current-session","status":"running"}',
                    "running-sha",
                ),
                "results/job_a.json": (json.dumps(result, ensure_ascii=False), "result-sha"),
            }

        def read_text(self, path):
            if path not in self.files:
                raise GitHubError(f"GitHub HTTP 404: {path} not found")
            return self.files[path]

        def write_text_if_absent(self, path, content, message):
            if path not in self.files:
                self.files[path] = (content, f"sha-{path}")
            return {"created": path in self.files}

        def delete(self, path, sha, message):
            assert self.files[path][1] == sha
            self.files.pop(path)

        def close(self):
            pass

    client = FakeClient()
    monkeypatch.setattr(agent_module, "GitHubClient", lambda *_args, **_kwargs: client)
    agent = CloudAgent.__new__(CloudAgent)
    agent.streams = [{
        "id": "stream_a", "name": "Поток A", "token": "x" * 24,
        "repository": "owner/site", "branch": "main",
    }]
    agent._task_events = {}
    agent.session_id = "current-session"
    updates = []
    agent.on_task_update = updates.append
    monkeypatch.setattr(agent, "_retry_cache_path", lambda *_args: Path("/not-existing-retry-cache.json"))

    result = agent.reset_orphan_task("stream_a", "job_a")

    assert result["status"] == "cancelled"
    assert "running/job_a.json" not in client.files
    assert "completed/job_a.json" in client.files
    assert json.loads(client.files["completed/job_a.json"][0])["recovery_id"] == recovery_id


def test_legacy_running_marker_without_session_id_can_be_reset_only_if_started_before_this_session(monkeypatch):
    from app.cloud_agent import agent as agent_module
    import pytest

    class FakeClient:
        def __init__(self):
            self.files = {
                "running/legacy_job.json": (
                    json.dumps({
                        "job_id": "legacy_job",
                        "status": "running",
                        "started_at": "2020-01-01T00:00:00+00:00",
                    }),
                    "running-sha",
                )
            }

        def read_text(self, path):
            if path not in self.files:
                raise GitHubError(f"GitHub HTTP 404: {path} not found")
            return self.files[path]

        def write_text_if_absent(self, path, content, message):
            if path not in self.files:
                self.files[path] = (content, f"sha-{path}")
            return {"created": path in self.files}

        def delete(self, path, sha, message):
            assert self.files[path][1] == sha
            self.files.pop(path)

        def close(self):
            pass

    client = FakeClient()
    monkeypatch.setattr(agent_module, "GitHubClient", lambda *_args, **_kwargs: client)
    agent = CloudAgent.__new__(CloudAgent)
    agent.streams = [{
        "id": "stream_a", "name": "Поток A", "token": "x" * 24,
        "repository": "owner/site", "branch": "main",
    }]
    agent._task_events = {}
    agent.session_id = "current-session"
    agent.session_started_at = "2026-11-26T08:00:00+00:00"
    agent.on_task_update = lambda _event: None
    monkeypatch.setattr(agent, "_retry_cache_path", lambda *_args: Path("/not-existing-retry-cache.json"))

    assert agent._is_legacy_orphan_marker(json.loads(client.files["running/legacy_job.json"][0]))
    result = agent.reset_orphan_task("stream_a", "legacy_job")
    assert result["status"] == "cancelled"
    assert "running/legacy_job.json" not in client.files
    assert "completed/legacy_job.json" in client.files


def test_legacy_running_marker_without_timestamp_is_not_resettable():
    agent = CloudAgent.__new__(CloudAgent)
    agent.session_started_at = "2026-11-26T08:00:00+00:00"
    assert not agent._is_legacy_orphan_marker({"job_id": "missing-time"})
    assert not agent._is_legacy_orphan_marker({
        "job_id": "recent", "started_at": "2026-11-26T08:00:00+00:00",
    })
    assert not agent._is_legacy_orphan_marker({
        "job_id": "new-session", "started_at": "2020-01-01T00:00:00+00:00",
        "worker_session_id": "another-session",
    })


def test_compact_task_table_uses_faded_single_line_labels_with_full_tooltips():
    _app()
    table = ActiveTasksTable()
    event = {
        "event": "queued",
        "state": "queued",
        "stream_id": "stream_long",
        "stream_name": "Очень длинное название рабочего потока для проверки обрезки",
        "repository": "owner/a-very-long-repository-name-that-does-not-fit",
        "branch": "feature/a-very-long-branch-name",
        "job_id": "job_long_identifier_123456789",
        "title": "Очень длинное описание задания, которое не должно растягивать строку активных заданий",
        "stage": "Ожидает свободного исполнителя",
    }
    table.apply_event(event)

    flow_cell = table.table.cellWidget(0, 0)
    task_cell = table.table.cellWidget(0, 1)
    flow_labels = flow_cell.findChildren(FadeTextLabel)
    task_labels = task_cell.findChildren(FadeTextLabel)

    assert len(flow_labels) == 2
    assert flow_labels[0].full_text == event["stream_name"]
    assert flow_labels[0].toolTip() == event["stream_name"]
    assert flow_labels[1].full_text == f'{event["repository"]} · {event["branch"]}'
    assert task_labels[0].full_text == event["title"]
    assert task_labels[0].toolTip() == event["title"]
    assert table.table.wordWrap() is False
    assert table.table.rowHeight(0) == 48
    assert table.table.minimumHeight() < 190
    table.close()


def test_action_column_uses_icon_only_buttons_with_full_hover_tooltips():
    _app()
    table = ActiveTasksTable()
    task = {
        "event": "queued",
        "state": "queued",
        "stream_id": "stream_a",
        "stream_name": "Сайт",
        "repository": "owner/site",
        "branch": "main",
        "job_id": "job_a",
        "title": "Задание",
    }
    table.apply_event(task)

    action_cell = table.table.cellWidget(0, 6)
    buttons = action_cell.findChildren(QToolButton)
    assert len(buttons) == 1
    button = buttons[0]
    assert button.objectName() == "TaskActionButton"
    assert button.text() == ""
    assert not button.icon().isNull()
    assert "Удалить" in button.toolTip()
    assert button.accessibleName() == button.toolTip()

    requested = []
    table.actionRequested.connect(lambda *args: requested.append(args))
    button.click()
    assert requested == [("remove", "stream_a", "job_a")]
    table.close()





def test_attention_row_offers_permanent_delete_only_for_confirmed_orphans():
    _app()
    table = ActiveTasksTable()
    common = {
        "stream_id": "stream_a", "stream_name": "Сайт",
        "repository": "owner/site", "branch": "main",
        "job_id": "job_a", "title": "Зависшее задание",
    }
    table.apply_event({
        **common, "event": "attention", "state": "attention",
        "local_active": False, "can_reset": True,
    })
    action_cell = table.table.cellWidget(0, 6)
    buttons = action_cell.findChildren(QToolButton)
    actions = {button.property("taskAction"): button for button in buttons}
    assert set(actions) == {"inspect", "delete"}
    assert "Удалить зависшее задание" in actions["delete"].toolTip()

    requested = []
    table.actionRequested.connect(lambda *args: requested.append(args))
    actions["delete"].click()
    assert requested == [("delete", "stream_a", "job_a")]
    table.close()


def test_attention_row_never_offers_delete_for_a_locally_active_task():
    _app()
    table = ActiveTasksTable()
    table.apply_event({
        "event": "attention", "state": "attention",
        "stream_id": "stream_a", "stream_name": "Сайт",
        "repository": "owner/site", "branch": "main",
        "job_id": "job_a", "title": "Ещё выполняется",
        "local_active": True, "can_reset": True,
    })
    actions = {
        button.property("taskAction")
        for button in table.table.cellWidget(0, 6).findChildren(QToolButton)
    }
    assert "delete" not in actions
    assert "cancel" in actions
    table.close()


def test_delete_orphan_task_removes_only_matching_job_files_in_one_commit(monkeypatch):
    from app.cloud_agent import agent as agent_module

    class FakeClient:
        def __init__(self):
            marker = {
                "job_id": "job_a", "stream_id": "stream_a",
                "worker_session_id": "old-session", "status": "running",
            }
            self.files = {
                "running/job_a.json": (json.dumps(marker), "running-sha"),
                "results/job_a.json": ('{"status":"partial"}', "result-sha"),
                "uploads/job_a/input.zip": ("input", "input-sha"),
                "artifacts/job_a/output/index.html": ("output", "output-sha"),
                "uploads/job_ab/keep.zip": ("sibling", "sibling-sha"),
                "artifacts/job_b/keep.txt": ("other", "other-sha"),
                "results/job_b.json": ('{"status":"completed"}', "other-result-sha"),
            }
            self.head = "head-before"
            self.commit_calls = []

        def get_recursive_tree(self):
            entries = {
                path: {"path": path, "type": "blob", "sha": sha}
                for path, (_content, sha) in self.files.items()
            }
            return self.head, entries

        def read_text(self, path):
            if path not in self.files:
                raise GitHubError(f"GitHub HTTP 404: {path} not found")
            return self.files[path]

        def commit_tree_changes(self, files, delete_paths, message, *, expected_head_sha=None):
            assert files == {}
            assert expected_head_sha == self.head
            paths = list(delete_paths)
            self.commit_calls.append((paths, message, expected_head_sha))
            for path in paths:
                self.files.pop(path, None)
            self.head = "head-after"
            return {"commit": self.head, "files": [], "deleted": paths}

        def close(self):
            pass

    client = FakeClient()
    monkeypatch.setattr(agent_module, "GitHubClient", lambda *_args, **_kwargs: client)
    agent = CloudAgent.__new__(CloudAgent)
    agent.streams = [{
        "id": "stream_a", "name": "Поток A", "token": "x" * 24,
        "repository": "owner/site", "branch": "main",
    }]
    agent._task_lock = threading.RLock()
    agent._task_events = {}
    agent.session_id = "current-session"
    agent.on_task_update = lambda _event: None
    cache_removed = []
    agent._remove_retry_cache = lambda stream_id, job_id: cache_removed.append((stream_id, job_id))

    result = agent.delete_orphan_task("stream_a", "job_a")

    deleted = set(client.commit_calls[0][0])
    assert deleted == {
        "running/job_a.json", "results/job_a.json",
        "uploads/job_a/input.zip", "artifacts/job_a/output/index.html",
    }
    assert result["removed"] is True
    assert result["deleted_count"] == 4
    assert len(client.commit_calls) == 1
    assert "uploads/job_ab/keep.zip" in client.files
    assert "artifacts/job_b/keep.txt" in client.files
    assert "results/job_b.json" in client.files
    assert cache_removed == [("stream_a", "job_a")]





def test_delete_orphan_task_removes_terminal_failed_job_without_running_marker(monkeypatch):
    from app.cloud_agent import agent as agent_module

    class FakeClient:
        def __init__(self):
            completed = {
                "job_id": "job_a", "stream_id": "stream_a", "status": "failed",
            }
            self.files = {
                "completed/job_a.json": (json.dumps(completed), "completed-sha"),
                "results/job_a.json": ('{"status":"failed","error":"script failed"}', "result-sha"),
                "uploads/job_a/input.zip": ("input", "input-sha"),
                "artifacts/job_a/log.txt": ("traceback", "artifact-sha"),
                "uploads/job_ab/keep.zip": ("sibling", "sibling-sha"),
            }
            self.head = "head-before"
            self.commit_calls = []

        def get_recursive_tree(self):
            return self.head, {
                path: {"path": path, "type": "blob", "sha": sha}
                for path, (_content, sha) in self.files.items()
            }

        def read_text(self, path):
            if path not in self.files:
                raise GitHubError(f"GitHub HTTP 404: {path} not found")
            return self.files[path]

        def commit_tree_changes(self, files, delete_paths, message, *, expected_head_sha=None):
            assert files == {}
            assert expected_head_sha == self.head
            paths = list(delete_paths)
            self.commit_calls.append(paths)
            for path in paths:
                self.files.pop(path, None)
            self.head = "head-after"
            return {"commit": self.head, "files": [], "deleted": paths}

        def close(self):
            pass

    client = FakeClient()
    monkeypatch.setattr(agent_module, "GitHubClient", lambda *_args, **_kwargs: client)
    agent = CloudAgent.__new__(CloudAgent)
    agent.streams = [{
        "id": "stream_a", "name": "Поток A", "token": "x" * 24,
        "repository": "owner/site", "branch": "main",
    }]
    agent._task_lock = threading.RLock()
    agent._task_events = {}
    agent.session_id = "current-session"
    agent.on_task_update = lambda _event: None
    cache_removed = []
    agent._remove_retry_cache = lambda stream_id, job_id: cache_removed.append((stream_id, job_id))

    result = agent.delete_orphan_task("stream_a", "job_a")

    assert set(client.commit_calls[0]) == {
        "completed/job_a.json", "results/job_a.json",
        "uploads/job_a/input.zip", "artifacts/job_a/log.txt",
    }
    assert result["removed"] is True
    assert result["deleted_count"] == 4
    assert "uploads/job_ab/keep.zip" in client.files
    assert cache_removed == [("stream_a", "job_a")]


def test_delete_orphan_task_preserves_successfully_completed_jobs(monkeypatch):
    from app.cloud_agent import agent as agent_module
    import pytest

    class FakeClient:
        def __init__(self):
            self.files = {
                "completed/job_a.json": (
                    '{"job_id":"job_a","stream_id":"stream_a","status":"completed"}',
                    "completed-sha",
                ),
                "results/job_a.json": ('{"status":"completed"}', "result-sha"),
            }
            self.commit_calls = 0

        def get_recursive_tree(self):
            return "head", {
                path: {"path": path, "type": "blob", "sha": sha}
                for path, (_content, sha) in self.files.items()
            }

        def read_text(self, path):
            if path not in self.files:
                raise GitHubError(f"GitHub HTTP 404: {path} not found")
            return self.files[path]

        def commit_tree_changes(self, *args, **kwargs):
            self.commit_calls += 1
            return {"commit": "unexpected"}

        def close(self):
            pass

    client = FakeClient()
    monkeypatch.setattr(agent_module, "GitHubClient", lambda *_args, **_kwargs: client)
    agent = CloudAgent.__new__(CloudAgent)
    agent.streams = [{
        "id": "stream_a", "token": "x" * 24,
        "repository": "owner/site", "branch": "main",
    }]
    agent._task_lock = threading.RLock()
    agent._task_events = {}
    agent.session_id = "current-session"
    agent.on_task_update = lambda _event: None
    agent._remove_retry_cache = lambda *_args: None

    with pytest.raises(RuntimeError, match="успешно завершено"):
        agent.delete_orphan_task("stream_a", "job_a")
    assert client.commit_calls == 0


def test_terminal_failed_and_cancelled_rows_offer_permanent_delete():
    _app()
    table = ActiveTasksTable()
    for status in ("failed", "cancelled"):
        table.apply_event({
            "event": status, "state": status,
            "stream_id": "stream_a", "stream_name": "Сайт",
            "repository": "owner/site", "branch": "main",
            "job_id": f"job_{status}", "title": f"Задание {status}",
            "retry_available": False,
        })
    actions = {}
    for row in range(table.table.rowCount()):
        task_id = table._visible_records[row]["job_id"]
        actions[task_id] = {
            button.property("taskAction")
            for button in table.table.cellWidget(row, 6).findChildren(QToolButton)
        }
    assert actions["job_failed"] == {"delete"}
    assert actions["job_cancelled"] == {"delete"}
    table.close()



def test_delete_orphan_task_refuses_current_session_or_inbox_job(monkeypatch):
    from app.cloud_agent import agent as agent_module
    import pytest

    class FakeClient:
        def __init__(self, marker, include_inbox=False):
            self.files = {
                "running/job_a.json": (json.dumps(marker), "running-sha"),
            }
            if include_inbox:
                self.files["inbox/job_a.json"] = ('{"job_id":"job_a"}', "inbox-sha")
            self.commit_calls = 0

        def get_recursive_tree(self):
            return "head", {
                path: {"path": path, "type": "blob", "sha": sha}
                for path, (_content, sha) in self.files.items()
            }

        def read_text(self, path):
            if path not in self.files:
                raise GitHubError(f"GitHub HTTP 404: {path} not found")
            return self.files[path]

        def commit_tree_changes(self, *args, **kwargs):
            self.commit_calls += 1
            return {"commit": "unexpected"}

        def close(self):
            pass

    def make_agent(client):
        monkeypatch.setattr(agent_module, "GitHubClient", lambda *_args, **_kwargs: client)
        agent = CloudAgent.__new__(CloudAgent)
        agent.streams = [{
            "id": "stream_a", "token": "x" * 24,
            "repository": "owner/site", "branch": "main",
        }]
        agent._task_lock = threading.RLock()
        agent._task_events = {}
        agent.session_id = "current-session"
        agent.session_started_at = "2026-11-26T08:00:00+00:00"
        agent._remove_retry_cache = lambda *_args: None
        agent.on_task_update = lambda _event: None
        return agent

    current = FakeClient({
        "job_id": "job_a", "worker_session_id": "current-session",
    })
    with pytest.raises(RuntimeError, match="текущей сессии"):
        make_agent(current).delete_orphan_task("stream_a", "job_a")
    assert current.commit_calls == 0

    inbox = FakeClient({
        "job_id": "job_a", "worker_session_id": "old-session",
    }, include_inbox=True)
    with pytest.raises(RuntimeError, match="inbox"):
        make_agent(inbox).delete_orphan_task("stream_a", "job_a")
    assert inbox.commit_calls == 0


def test_delete_orphan_task_refuses_when_local_executor_is_registered(monkeypatch):
    from app.cloud_agent import agent as agent_module
    import pytest

    class FakeClient:
        def __init__(self):
            self.closed = False
        def close(self):
            self.closed = True

    client = FakeClient()
    monkeypatch.setattr(agent_module, "GitHubClient", lambda *_args, **_kwargs: client)
    agent = CloudAgent.__new__(CloudAgent)
    agent.streams = [{
        "id": "stream_a", "token": "x" * 24,
        "repository": "owner/site", "branch": "main",
    }]
    agent._task_lock = threading.RLock()
    agent._task_events = {("stream_a", "job_a"): threading.Event()}
    agent.session_id = "current-session"

    with pytest.raises(RuntimeError, match="локальный исполнитель"):
        agent.delete_orphan_task("stream_a", "job_a")
    assert client.closed is True


def test_overview_numeric_card_values_are_never_faded_or_truncated():
    _app()
    from PySide6.QtWidgets import QLabel, QSizePolicy
    from app.main import MainWindow

    card = MainWindow._card(None, "Подключено потоков", "12 / 12", "из включённых")
    assert type(card.value_label) is QLabel
    assert card.value_label.text() == "12 / 12"
    assert card.value_label.sizePolicy().horizontalPolicy() == QSizePolicy.Policy.Minimum
    card.value_label.setText("123 / 123")
    assert card.value_label.text() == "123 / 123"
    assert card.value_label.sizeHint().width() > 0
    card.close()


def test_running_action_button_is_icon_only_and_has_stop_tooltip():
    _app()
    table = ActiveTasksTable()
    table.apply_event({
        "event": "started",
        "state": "running",
        "stream_id": "stream_a",
        "stream_name": "Сайт",
        "repository": "owner/site",
        "branch": "main",
        "job_id": "job_a",
        "title": "Синхронизация",
        "local_active": True,
    })
    action_cell = table.table.cellWidget(0, 6)
    button = action_cell.findChild(QToolButton)
    assert button is not None
    assert button.text() == ""
    assert "Остановить" in button.toolTip()
    table.close()


def test_help_icon_supports_hover_tooltip_and_click_help():
    _app()
    from app.ui.help import help_icon

    description = "Подключённые потоки — это включённые репозитории с подтверждённым соединением."
    button = help_icon(description)
    assert button.text() == "?"
    assert button.objectName() == "HelpIcon"
    assert button.toolTip() == description
    assert button.width() == 18
    button.click()
    button.close()


def test_overview_compact_metric_cards_have_contextual_help_and_horizontal_layout():
    root = Path(__file__).resolve().parents[1]
    source = (root / "app" / "main.py").read_text(encoding="utf-8")
    card = source.split("def _card(", 1)[1].split("def _build_overview_page", 1)[0]
    overview = source.split("def _build_overview_page", 1)[1].split("def _on_task_update", 1)[0]

    assert "layout = QHBoxLayout(frame)" in card
    assert "frame.setMinimumHeight(72)" in card
    assert "help_icon(help_text, frame)" in card
    assert overview.count("help_text=") >= 7
    assert "Подключено потоков" in overview
    assert "Статистика работы" in overview



def test_confirmed_failure_is_archived_after_sixty_seconds_and_survives_restart(tmp_path):
    _app()
    history_path = tmp_path / "task_history.json"
    table = ActiveTasksTable(history_path=history_path)
    common = {
        "stream_id": "stream_a", "stream_name": "Сайт",
        "repository": "owner/site", "branch": "main",
        "job_id": "job_failed", "title": "Проверка сайта",
        "state": "failed", "event": "failed",
        "detail": "HTTP 500: ошибка сервера",
        "retry_available": True,
    }
    finished_at = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
    table.apply_event({**common, "finished_at": finished_at})
    assert table.table.rowCount() == 1
    assert table.history_table.rowCount() == 0

    table._tasks["stream_a::job_failed"]["finished_at"] = (
        datetime.now(timezone.utc) - timedelta(seconds=61)
    ).isoformat()
    table.tick()

    assert table.table.rowCount() == 0
    assert table.history_table.rowCount() == 1
    payload = json.loads(history_path.read_text(encoding="utf-8"))
    assert payload["schema"] == ActiveTasksTable.HISTORY_SCHEMA
    assert payload["items"][0]["job_id"] == "job_failed"
    assert payload["items"][0]["detail"] == "HTTP 500: ошибка сервера"

    table.history_toggle.click()
    assert table.history_toggle.isChecked()
    assert not table.history_table.isHidden()

    reloaded = ActiveTasksTable(history_path=history_path)
    assert reloaded.history_table.rowCount() == 1
    assert reloaded._history["stream_a::job_failed"]["state"] == "failed"
    table.close()
    reloaded.close()


def test_failed_history_keeps_report_retry_and_manual_delete_actions(tmp_path):
    _app()
    table = ActiveTasksTable(history_path=tmp_path / "history.json")
    finished_at = (datetime.now(timezone.utc) - timedelta(seconds=61)).isoformat()
    table.apply_event({
        "event": "cancelled", "state": "cancelled",
        "stream_id": "stream_a", "stream_name": "Сайт",
        "repository": "owner/site", "branch": "main",
        "job_id": "job_cancelled", "title": "Остановленное задание",
        "detail": "Остановка подтверждена", "finished_at": finished_at,
        "retry_available": True,
    })
    assert table.table.rowCount() == 0
    assert table.history_table.rowCount() == 1
    actions = {
        button.property("taskAction")
        for button in table.history_table.cellWidget(0, 4).findChildren(QToolButton)
    }
    assert actions == {"open_report", "retry", "delete"}

    requested = []
    table.actionRequested.connect(lambda *args: requested.append(args))
    buttons = table.history_table.cellWidget(0, 4).findChildren(QToolButton)
    next(button for button in buttons if button.property("taskAction") == "open_report").click()
    assert requested[-1] == ("open_report", "stream_a", "job_cancelled")
    next(button for button in buttons if button.property("taskAction") == "delete").click()
    assert requested[-1] == ("delete", "stream_a", "job_cancelled")

    table.apply_event({
        "event": "removed", "stream_id": "stream_a", "job_id": "job_cancelled",
    })
    assert table.history_table.rowCount() == 0
    table.close()


def test_active_tasks_are_sorted_newest_first_regardless_of_status():
    _app()
    table = ActiveTasksTable(history_path=Path("unused-history.json"))
    base = datetime.now(timezone.utc)
    common = {
        "stream_id": "stream_a", "stream_name": "Сайт",
        "repository": "owner/site", "branch": "main",
    }
    table.apply_event({
        **common, "event": "queued", "state": "queued",
        "job_id": "older", "title": "Старое задание",
        "queued_at": (base - timedelta(minutes=5)).isoformat(),
    })
    table.apply_event({
        **common, "event": "queued", "state": "queued",
        "job_id": "newer", "title": "Новое задание",
        "queued_at": (base - timedelta(minutes=1)).isoformat(),
    })
    assert [item["job_id"] for item in table._visible_records] == ["newer", "older"]
    table.close()


def test_dark_theme_task_action_icons_use_high_contrast_semantic_colors():
    _app()
    table = ActiveTasksTable(history_path=Path("unused-history.json"))
    table.apply_event({
        "event": "queued", "state": "queued",
        "stream_id": "stream_a", "stream_name": "Сайт",
        "repository": "owner/site", "branch": "main",
        "job_id": "job_a", "title": "Задание",
    })
    table.set_theme("dark")
    buttons = table.table.cellWidget(0, 6).findChildren(QToolButton)
    remove = next(button for button in buttons if button.property("taskAction") == "remove")
    image = remove.icon().pixmap(32, 32).toImage()
    visible_pixels = [
        image.pixelColor(x, y)
        for y in range(image.height())
        for x in range(image.width())
        if image.pixelColor(x, y).alpha() > 0
    ]
    assert visible_pixels
    assert max(pixel.red() for pixel in visible_pixels) > 220
    assert remove.toolTip()
    table.close()
