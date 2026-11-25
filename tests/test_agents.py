from __future__ import annotations

import pytest

from app.core.agents import (
    build_agent_chat_prompt,
    normalize_agent_records,
    reconcile_agent_tombstones,
    resolve_agent_for_job,
    slugify_agent_id,
    validate_agent_public_text,
)


def _profile(**overrides):
    value = {
        "id": "site-specialist",
        "name": "Специалист по сайтам",
        "role": "Разработка и обслуживание сайтов",
        "description": "Работает с сайтами и их файлами.",
        "instructions": "Выполняй поручения основного ИИ, проверяй изменения и сообщай результат.",
        "enabled": True,
    }
    value.update(overrides)
    return value


def test_slugify_agent_id_is_ascii_and_stable():
    assert slugify_agent_id("Архивный помощник") == "arhivnyj-pomoshchnik"
    assert slugify_agent_id("Web / Research Agent") == "web-research-agent"


def test_normalize_agent_records_validates_unique_ids_and_ignores_old_restrictions():
    legacy_profile = _profile(
        allowed_tasks=["filesystem.list"],
        allow_python=False,
        stream_ids=["main"],
        max_timeout_seconds=120,
    )
    records = normalize_agent_records({"agents": [legacy_profile]})
    assert records[0]["id"] == "site-specialist"
    assert "allowed_tasks" not in records[0]
    assert "allow_python" not in records[0]
    assert "stream_ids" not in records[0]
    assert "max_timeout_seconds" not in records[0]

    with pytest.raises(ValueError, match="повторяется"):
        normalize_agent_records({"agents": [_profile(), _profile(name="Дубликат")]})


def test_enabled_agent_can_run_any_supported_operation_on_any_configured_stream():
    # Old restrictive fields can remain in an old config; they are ignored.
    cloud = {"agents": [_profile(
        allowed_tasks=["filesystem.list"],
        allow_python=False,
        stream_ids=["main"],
        max_timeout_seconds=30,
    )]}
    json_job = resolve_agent_for_job(cloud, "site-specialist", "website-a", "task")
    python_job = resolve_agent_for_job(cloud, "site-specialist", "website-b", "python")
    assert json_job["name"] == "Специалист по сайтам"
    assert python_job["name"] == "Специалист по сайтам"


def test_disabled_or_unknown_agent_is_rejected():
    cloud = {"agents": [_profile()]}
    with pytest.raises(ValueError, match="отключён"):
        resolve_agent_for_job({"agents": [_profile(enabled=False)]}, "site-specialist", "main", "task")
    with pytest.raises(ValueError, match="не найден"):
        resolve_agent_for_job(cloud, "missing-agent", "main", "task")
    with pytest.raises(ValueError, match="не поддерживается"):
        resolve_agent_for_job(cloud, "site-specialist", "main", "ftp")


def test_legacy_job_without_agent_id_remains_compatible():
    assert resolve_agent_for_job({"agents": []}, "", "main", "python") is None


def test_json_task_runner_has_no_per_agent_operation_allowlist():
    from app.cloud_agent.agent import CloudAgent

    code = CloudAgent._build_json_task_runner_code({
        "tasks": [{"id": "step1", "name": "filesystem.list", "parameters": {"path": "."}}],
    })
    assert "_cloud_agent_dispatch" in code
    assert "_cloud_agent_allowed" not in code
    assert "Agent profile does not allow task" not in code


def test_generated_prompt_gives_full_profile_capabilities_and_all_streams():
    profile = _profile(
        allowed_tasks=["filesystem.list"],
        allow_python=False,
        stream_ids=["main"],
    )
    prompt = build_agent_chat_prompt(profile, [
        {"id": "main", "name": "Основной поток", "repository": "owner/queue"},
        {"id": "site-shop", "name": "Магазин", "site_url": "https://shop.example"},
    ])
    assert "agent_id: site-specialist" in prompt
    assert '"agent_id": "site-specialist"' in prompt
    assert "https://shop.example" in prompt
    assert "нет собственного списка разрешённых операций" in prompt
    assert "нет персональных ограничений на рабочие потоки" in prompt
    assert "operation='python'" in prompt


def test_agent_secret_placeholders_are_validated_and_preserved_without_values():
    profile = _profile(secrets=[{
        "name": "DEEPSEEK_API_KEY",
        "placeholder": "{{DEEPSEEK_API_KEY}}",
        "label": "DeepSeek API key",
        "reference": "vault:v1:" + "a" * 32,
    }])
    normalized = normalize_agent_records({"agents": [profile]})[0]
    assert normalized["secrets"][0]["name"] == "DEEPSEEK_API_KEY"
    assert normalized["secrets"][0]["placeholder"] == "{{DEEPSEEK_API_KEY}}"
    assert "value" not in normalized["secrets"][0]

    with pytest.raises(ValueError, match="Кодовое слово"):
        normalize_agent_records({"agents": [_profile(secrets=[{
            "name": "DEEPSEEK_API_KEY",
            "placeholder": "{{WRONG_KEY}}",
            "reference": "vault:v1:" + "a" * 32,
        }])]})

    with pytest.raises(ValueError, match="зашифрованная ссылка"):
        normalize_agent_records({"agents": [_profile(secrets=[{
            "name": "DEEPSEEK_API_KEY",
            "placeholder": "{{DEEPSEEK_API_KEY}}",
            "reference": "plain-api-key",
        }])]})


def test_agent_public_metadata_rejects_plaintext_secrets_but_accepts_placeholders():
    profile = _profile(
        description="Uses {{DEEPSEEK_API_KEY}} for API requests.",
        instructions="Read the key from context['secrets']['DEEPSEEK_API_KEY'].",
    )
    validate_agent_public_text(profile, ["actual-secret-value"])
    profile["instructions"] = "Use actual-secret-value for authorization."
    with pytest.raises(ValueError, match="настоящее значение секрета"):
        validate_agent_public_text(profile, ["actual-secret-value"])



def test_imported_agent_secret_can_be_unconfigured_but_cannot_run():
    profile = _profile(secrets=[{
        "name": "SERVICE_API_KEY",
        "placeholder": "{{SERVICE_API_KEY}}",
        "label": "SERVICE_API_KEY",
        "reference": "",
    }], enabled=False)
    normalized = normalize_agent_records({"agents": [profile]})[0]
    assert normalized["secrets"][0]["reference"] == ""
    assert normalized["enabled"] is False

    with pytest.raises(ValueError, match="не настроены"):
        resolve_agent_for_job({"agents": [{**profile, "enabled": True}]}, "site-specialist", "main", "python")



def test_agent_tombstones_record_deletions_and_clear_only_after_readd():
    existing = [{"id": "older-agent", "deleted_at": "2026-11-20T10:00:00Z"}]
    previous = [_profile(), _profile(id="removed-agent")]
    current = [_profile()]
    removed = reconcile_agent_tombstones(
        existing, previous, current, deleted_at="2026-11-25T10:00:00Z"
    )
    assert removed == [
        {"id": "older-agent", "deleted_at": "2026-11-20T10:00:00Z"},
        {"id": "removed-agent", "deleted_at": "2026-11-25T10:00:00Z"},
    ]

    restored = reconcile_agent_tombstones(removed, [], [_profile(id="removed-agent")])
    assert restored == [{"id": "older-agent", "deleted_at": "2026-11-20T10:00:00Z"}]


def test_agent_job_requires_the_target_installation_id():
    import json

    from app.cloud_agent.agent import CloudAgent

    class Config:
        def snapshot(self):
            return {"cloud_agent": {
                "installation_id": "a" * 32,
                "agents": [_profile()],
            }}

    class GitHub:
        def read_text(self, path):
            job = {
                "schema": "chat-cloud-job/v4",
                "job_id": "wrong-device-job",
                "stream_id": "main",
                "agent_id": "site-specialist",
                "installation_id": "b" * 32,
                "operation": "agent",
                "parameters": {},
            }
            return json.dumps(job), "sha"

    agent = object.__new__(CloudAgent)
    agent.config = Config()
    with pytest.raises(ValueError, match="другой установке"):
        agent._process_job(
            {"name": "wrong-device-job.json"},
            stream={"id": "main", "name": "Main"},
            github=GitHub(),
        )
