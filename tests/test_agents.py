from __future__ import annotations

import pytest

from app.core.agents import (
    DEFAULT_ALLOWED_TASKS,
    build_agent_chat_prompt,
    normalize_agent_records,
    resolve_agent_for_job,
    slugify_agent_id,
)


def _profile(**overrides):
    value = {
        "id": "file-helper",
        "name": "Файловый помощник",
        "role": "Работа с файлами",
        "description": "Проверяет файлы на компьютере.",
        "instructions": "Сначала найди нужный файл, затем проверь его свойства.",
        "allowed_tasks": ["filesystem.list", "filesystem.find", "archive.inspect"],
        "allow_python": False,
        "stream_ids": ["main"],
        "max_timeout_seconds": 900,
        "enabled": True,
    }
    value.update(overrides)
    return value


def test_slugify_agent_id_is_ascii_and_stable():
    assert slugify_agent_id("Архивный помощник") == "arhivnyj-pomoshchnik"
    assert slugify_agent_id("Web / Research Agent") == "web-research-agent"


def test_normalize_agent_records_validates_unique_ids_and_permissions():
    records = normalize_agent_records({"agents": [_profile()]})
    assert records[0]["id"] == "file-helper"
    assert records[0]["allowed_tasks"] == ["filesystem.list", "filesystem.find", "archive.inspect"]
    with pytest.raises(ValueError, match="повторяется"):
        normalize_agent_records({"agents": [_profile(), _profile(name="Дубликат")]})
    with pytest.raises(ValueError, match="неизвестная операция"):
        normalize_agent_records({"agents": [_profile(allowed_tasks=["database.drop_all"])]})


def test_profile_must_have_tool_or_python_permission():
    with pytest.raises(ValueError, match="хотя бы одна операция"):
        normalize_agent_records({"agents": [_profile(allowed_tasks=[])]})


def test_resolve_agent_enforces_enabled_state_stream_and_python_permission():
    cloud = {"agents": [_profile()]}
    assert resolve_agent_for_job(cloud, "file-helper", "main", "task")["name"] == "Файловый помощник"
    with pytest.raises(ValueError, match="не имеет доступа"):
        resolve_agent_for_job(cloud, "file-helper", "site-shop", "task")
    with pytest.raises(ValueError, match="Python-кода"):
        resolve_agent_for_job(cloud, "file-helper", "main", "python")
    with pytest.raises(ValueError, match="отключён"):
        resolve_agent_for_job({"agents": [_profile(enabled=False)]}, "file-helper", "main", "task")
    with pytest.raises(ValueError, match="не найден"):
        resolve_agent_for_job(cloud, "missing-agent", "main", "task")


def test_legacy_job_without_agent_id_remains_compatible():
    assert resolve_agent_for_job({"agents": []}, "", "main", "python") is None


def test_profile_boolean_permissions_must_be_boolean_values():
    with pytest.raises(ValueError, match="логическим значением"):
        normalize_agent_records({"agents": [_profile(allow_python="false")]})
    with pytest.raises(ValueError, match="логическим значением"):
        normalize_agent_records({"agents": [_profile(enabled="false")]})
 

def test_python_permission_and_stream_wildcard_are_explicit():
    profile = _profile(allow_python=True, stream_ids=[])
    resolved = resolve_agent_for_job({"agents": [profile]}, "file-helper", "site-blog", "python")
    assert resolved["allow_python"] is True
    assert resolved["stream_ids"] == []


def test_json_task_runner_embeds_and_enforces_profile_task_allowlist():
    from app.cloud_agent.agent import CloudAgent

    code = CloudAgent._build_json_task_runner_code(
        {"tasks": [{"id": "step1", "name": "filesystem.list", "parameters": {}}]},
        allowed_tasks=["filesystem.list"],
    )
    assert "_cloud_agent_allowed" in code
    assert "'filesystem.list'" in code
    assert "Agent profile does not allow task" in code

    legacy_code = CloudAgent._build_json_task_runner_code(
        {"tasks": [{"id": "step1", "name": "filesystem.list", "parameters": {}}]}
    )
    assert "_cloud_agent_allowed" not in legacy_code


def test_copyable_prompt_contains_id_allowed_tasks_streams_and_python_rule():
    profile = _profile()
    prompt = build_agent_chat_prompt(profile, [
        {"id": "main", "name": "Основной поток", "repository": "owner/queue"},
        {"id": "site-shop", "name": "Магазин", "site_url": "https://shop.example"},
    ])
    assert "agent_id: file-helper" in prompt
    assert '"agent_id": "file-helper"' in prompt
    assert "filesystem.find" in prompt
    assert "https://shop.example" not in prompt  # profile only has main-stream access
    assert "Произвольный Python-код запрещён" in prompt
    assert "Не помещай пароли" in prompt
