from __future__ import annotations

import base64
import threading
import time

import pytest

from app.cloud_agent.agent import _RepositoryWriteGuard, CloudAgent
from app.cloud_agent.streams import normalize_stream_records, resolve_runtime_streams, route_job_stream, route_stream
from app.core.config import ConfigStore
from app.core.secret_store import (
    protect_secret, unprotect_secret, configure_default_vault, create_vault, unlock_vault, lock_vault,
)


@pytest.fixture(scope="module", autouse=True)
def portable_test_vault(tmp_path_factory):
    path = tmp_path_factory.mktemp("cloud-agent-streams") / "data" / "vault" / "secrets.vault"
    configure_default_vault(path)
    password = "Stream test master passphrase 2026!"
    if path.is_file():
        unlock_vault(password, path)
    else:
        create_vault(password, path)
    try:
        yield path
    finally:
        lock_vault()
        configure_default_vault(None)


def _cloud_config(streams=None):
    return {
        "repository": "owner/main-queue",
        "branch": "main",
        "token_enc": protect_secret("ghp_" + "p" * 35),
        "streams": list(streams or []),
    }




def test_config_migrates_primary_connection_into_an_ordinary_stream(tmp_path, monkeypatch, portable_test_vault):
    import json
    import app.core.config as config_module

    sandbox_root = tmp_path / "sandbox"
    sandbox_root.mkdir()
    monkeypatch.setattr(config_module, "SANDBOX_ROOT", sandbox_root)
    domain = "old-site.example"
    encoded_domain = base64.b64encode(domain.encode()).decode().rstrip("=")
    hosting_key = f"header.{encoded_domain}.signature"
    hosting_reference = protect_secret(hosting_key)
    (sandbox_root / "sbx_config.json").write_text(
        json.dumps({"site_key_ref": hosting_reference, "domain": domain}),
        encoding="utf-8",
    )
    old_token = protect_secret("github-token-from-old-primary")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({
        "cloud_agent": {
            "repository": "owner/old-primary",
            "branch": "production",
            "token_enc": old_token,
            "main_site_url": f"https://{domain}",
            "poll_seconds": 120,
            "streams": [{
                "id": "site_second",
                "name": "Второй сайт",
                "site_url": f"https://{domain}",
                "repository": "owner/second",
                "branch": "stable",
                "enabled": True,
            }],
        },
        "sandbox": {"risk_acknowledged": False},
    }), encoding="utf-8")

    store = ConfigStore(config_path)
    cloud = store.snapshot()["cloud_agent"]
    streams = {item["id"]: item for item in cloud["streams"]}

    assert "default" in streams
    assert streams["default"]["legacy_ids"] == ["main"]
    assert streams["default"]["repository"] == "owner/old-primary"
    assert streams["default"]["branch"] == "production"
    assert streams["default"]["token_enc"] == old_token
    assert streams["default"]["site_key_enc"] == hosting_reference
    assert streams["site_second"]["repository"] == "owner/second"
    assert streams["site_second"]["token_enc"] == old_token
    assert streams["site_second"]["site_key_enc"] == hosting_reference
    assert cloud["repository"] == ""
    assert cloud["token_enc"] == ""
    assert cloud["main_site_url"] == ""
    assert cloud["poll_seconds"] == 5
    assert store.snapshot()["sandbox"]["risk_acknowledged"] is True






def test_config_migrates_existing_main_record_and_clears_root_credentials(tmp_path, portable_test_vault):
    import json

    old_token = protect_secret("old-main-token")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({
        "cloud_agent": {
            "repository": "owner/old-main",
            "branch": "production",
            "token_enc": old_token,
            "main_site_url": "https://legacy.example",
            "streams": [{
                "id": "main",
                "name": "Основной поток",
                "site_url": "https://legacy.example",
                "enabled": True,
            }],
        },
    }), encoding="utf-8")

    store = ConfigStore(config_path)
    cloud = store.snapshot()["cloud_agent"]
    streams = cloud["streams"]

    assert len(streams) == 1
    assert streams[0]["id"] == "default"
    assert streams[0]["legacy_ids"] == ["main"]
    assert streams[0]["repository"] == "owner/old-main"
    assert streams[0]["branch"] == "production"
    assert streams[0]["token_enc"] == old_token
    assert streams[0]["site_url"] == "https://legacy.example"
    assert cloud["repository"] == ""
    assert cloud["token_enc"] == ""

def test_config_migration_keeps_legacy_root_when_default_id_already_exists(tmp_path, portable_test_vault):
    import json

    old_primary_token = protect_secret("old-primary-token")
    ordinary_token = protect_secret("ordinary-default-token")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({
        "cloud_agent": {
            "repository": "owner/old-main",
            "branch": "production",
            "token_enc": old_primary_token,
            "streams": [{
                "id": "default",
                "name": "Уже существующий обычный поток",
                "repository": "owner/default-site",
                "branch": "stable",
                "token_enc": ordinary_token,
            }],
        },
    }), encoding="utf-8")

    store = ConfigStore(config_path)
    streams = {item["id"]: item for item in store.snapshot()["cloud_agent"]["streams"]}

    assert streams["legacy_main"]["repository"] == "owner/old-main"
    assert streams["legacy_main"]["branch"] == "production"
    assert streams["legacy_main"]["token_enc"] == old_primary_token
    assert streams["legacy_main"]["legacy_ids"] == ["main"]
    assert streams["default"]["repository"] == "owner/default-site"
    assert streams["default"]["branch"] == "stable"
    assert streams["default"]["token_enc"] == ordinary_token

def test_stream_without_token_inherits_primary_cloud_token():
    config = _cloud_config([{
        "id": "site_shop",
        "name": "Магазин",
        "site_url": "https://shop.example",
        "repository": "",
        "branch": "",
        "token_enc": "",
        "enabled": True,
    }])
    primary = "ghp_" + "p" * 35

    streams = resolve_runtime_streams(config, primary)

    shop = next(item for item in streams if item["id"] == "site_shop")
    assert shop["repository"] == "owner/main-queue"
    assert shop["branch"] == "main"
    assert shop["token"] == primary
    assert shop["token_source"] == "primary"
    assert shop["handler_config"] == {}


def test_stream_can_override_repository_branch_and_token():
    individual = "github_pat_" + "i" * 40
    config = _cloud_config([{
        "id": "site_stroyka",
        "name": "Стройка",
        "site_url": "https://stroyka.example",
        "repository": "owner/stroyka-queue",
        "branch": "worker/production",
        "token_enc": protect_secret(individual),
        "enabled": True,
    }])

    streams = resolve_runtime_streams(config, "ghp_" + "p" * 35)
    stream = next(item for item in streams if item["id"] == "site_stroyka")

    assert stream["repository"] == "owner/stroyka-queue"
    assert stream["branch"] == "worker/production"
    assert stream["token"] == individual
    assert stream["token_source"] == "individual"


def test_secondary_repository_blank_branch_is_resolved_by_its_default_branch():
    config = _cloud_config([{
        "id": "site_taxi",
        "name": "Такси",
        "site_url": "https://taxi.example",
        "repository": "owner/taxi-queue",
        "branch": "",
        "token_enc": "",
    }])

    streams = resolve_runtime_streams(config, "ghp_" + "p" * 35)
    taxi = next(item for item in streams if item["id"] == "site_taxi")
    assert taxi["repository"] == "owner/taxi-queue"
    assert taxi["branch"] == ""


def test_handler_key_is_local_and_bound_to_site_domain():
    domain = "site.example"
    encoded = base64.b64encode(domain.encode()).decode().rstrip("=")
    key = f"header.{encoded}.signature"
    config = _cloud_config([{
        "id": "site_one",
        "name": "Сайт 1",
        "site_url": "https://site.example",
        "site_key_enc": protect_secret(key),
    }])

    stream = next(
        item for item in resolve_runtime_streams(config, "ghp_" + "p" * 35)
        if item["id"] == "site_one"
    )
    assert stream["handler_config"]["api_key"] == key
    assert stream["handler_config"]["domain"] == domain
    assert stream["project_domain"] == domain



def test_canonical_site_key_is_used_for_server_operations():
    domain = "site.example"
    encoded = base64.b64encode(domain.encode()).decode().rstrip("=")
    canonical = f'{"u" * 64}.{encoded}.{"v" * 64}'
    config = _cloud_config([{
        "id": "site_one",
        "name": "Сайт 1",
        "site_url": "https://site.example",
        "site_key_enc": protect_secret(canonical),
    }])

    stream = next(
        item for item in resolve_runtime_streams(config, "ghp_" + "p" * 35)
        if item["id"] == "site_one"
    )
    assert stream["handler_config"]["api_key"] == canonical
    assert stream["handler_config"]["domain"] == domain

def test_legacy_hosting_key_aliases_are_not_automatically_migrated():
    domain = "site.example"
    encoded = base64.b64encode(domain.encode()).decode().rstrip("=")
    old_key = f'{"a" * 64}.{encoded}.{"b" * 64}'
    config = _cloud_config([{
        "id": "site_one",
        "name": "Сайт 1",
        "site_url": "https://site.example",
        "updater_key_enc": protect_secret(old_key),
        "handler_key_enc": protect_secret(old_key),
    }])

    record = next(
        item for item in normalize_stream_records(config)
        if item["id"] == "site_one"
    )
    assert record["site_key_enc"] == ""
    stream = next(
        item for item in resolve_runtime_streams(config, "ghp_" + "p" * 35)
        if item["id"] == "site_one"
    )
    assert stream["handler_config"] == {}
    assert stream["handler_config_error"] == ""

def test_mismatched_handler_key_is_not_passed_to_sandbox():
    other = "other.example"
    encoded = base64.b64encode(other.encode()).decode().rstrip("=")
    key = f"header.{encoded}.signature"
    config = _cloud_config([{
        "id": "site_one",
        "name": "Сайт 1",
        "site_url": "https://site.example",
        "site_key_enc": protect_secret(key),
    }])

    stream = next(
        item for item in resolve_runtime_streams(config, "ghp_" + "p" * 35)
        if item["id"] == "site_one"
    )
    assert stream["handler_config"] == {}
    assert stream["handler_config_error"]


def test_corrupt_individual_token_does_not_fall_back_to_primary():
    config = _cloud_config([{
        "id": "site_bad",
        "name": "Поток с повреждённым токеном",
        "site_url": "https://bad.example",
        # Broken DPAPI payload must not silently fall back to the primary token.
        "token_enc": "dpapi:v1:bm90LWRwYXBpLXBheWxvYWQ=",
    }])

    stream = next(
        item for item in resolve_runtime_streams(config, "ghp_" + "p" * 35)
        if item["id"] == "site_bad"
    )
    assert stream["token"] == ""
    assert stream["credential_error"]


def test_legacy_main_stream_id_routes_to_the_migrated_ordinary_stream():
    streams = [
        {"id": "default", "legacy_ids": ["main"], "name": "Рабочий"},
        {"id": "site_shop", "name": "Магазин"},
    ]
    with pytest.raises(ValueError, match="stream_id"):
        route_stream(streams, None)
    assert route_stream(streams, "main")["id"] == "default"
    assert route_stream(streams, "site_shop")["id"] == "site_shop"


def test_single_stream_legacy_job_routes_to_the_only_stream():
    streams = [{"id": "site_shop", "name": "Магазин"}]
    assert route_stream(streams, "")["id"] == "site_shop"


def test_multiple_streams_require_an_explicit_stream_id():
    streams = [
        {"id": "site_shop", "name": "Магазин"},
        {"id": "site_blog", "name": "Блог"},
    ]
    with pytest.raises(ValueError, match="stream_id"):
        route_stream(streams, None)
    assert route_stream(streams, "site_blog")["id"] == "site_blog"


def test_stream_id_must_match_repository_group():
    with pytest.raises(ValueError, match="не подключён"):
        route_stream([{"id": "site_shop"}], "site_other")


def test_stream_validation_rejects_duplicates_but_main_is_not_reserved():
    config = _cloud_config([
        {"id": "site_one", "name": "Первый"},
        {"id": "site_one", "name": "Дубликат"},
    ])
    with pytest.raises(ValueError, match="повторяется"):
        normalize_stream_records(config)

    assert normalize_stream_records({
        "streams": [{"id": "main", "name": "Обычный поток"}]
    })[0]["id"] == "main"


def test_disabled_stream_is_not_started():
    config = _cloud_config([{
        "id": "site_off",
        "name": "Отключённый",
        "enabled": False,
    }])
    streams = resolve_runtime_streams(config, "ghp_" + "p" * 35)
    assert [item["id"] for item in streams] == ["default"]


def test_stream_settings_save_does_not_change_update_token_or_keep_old_worker_setting(tmp_path):
    store = ConfigStore(tmp_path / "config.json")
    updater_token = protect_secret("updater-token-stays-separate")
    store.save({"updates": {"access_token_enc": updater_token}})
    store.save({"cloud_agent": {
        "streams": [{"id": "site_one", "name": "Сайт 1"}],
        "max_concurrent_jobs": 3,
        "poll_seconds": 90,
    }})

    loaded = store.snapshot()
    assert loaded["updates"]["access_token_enc"] == updater_token
    assert "max_concurrent_jobs" not in loaded["cloud_agent"]
    assert loaded["cloud_agent"]["poll_seconds"] == 5
    assert loaded["cloud_agent"]["streams"][0]["id"] == "site_one"



def test_stream_environment_contains_independent_browser_profile_and_download_paths(tmp_path):
    wrapped = CloudAgent._add_job_environment(
        "print('ok')",
        "job123",
        tmp_path / "input",
        tmp_path / "output",
        {
            "id": "site_shop",
            "name": "Магазин",
            "repository": "owner/shop",
            "branch": "production",
            "browser_profile_dir": str(tmp_path / "browser_profiles" / "site_shop"),
            "site_url": "https://shop.example",
            "project_domain": "shop.example",
        },
    )

    assert "CLOUD_AGENT_STREAM_ID" in wrapped
    assert "CLOUD_AGENT_REPOSITORY" in wrapped
    assert "CLOUD_AGENT_BRANCH" in wrapped
    assert "CLOUD_AGENT_BROWSER_PROFILE_DIR" in wrapped
    assert "CLOUD_AGENT_BROWSER_DOWNLOAD_DIR" in wrapped
    assert "CLOUD_AGENT_SITE_URL" in wrapped
    assert "CLOUD_AGENT_PROJECT_DOMAIN" in wrapped


def test_repository_write_guard_serializes_git_ref_mutations():
    class FakeGitHub:
        def __init__(self):
            self.active = 0
            self.max_active = 0
            self.lock = threading.Lock()

        def write_text(self, _path, _content, _message):
            with self.lock:
                self.active += 1
                self.max_active = max(self.max_active, self.active)
            time.sleep(0.025)
            with self.lock:
                self.active -= 1

    fake = FakeGitHub()
    guard_lock = threading.RLock()
    guarded = _RepositoryWriteGuard(fake, guard_lock)
    barrier = threading.Barrier(4)

    def write(index):
        barrier.wait()
        guarded.write_text(f"results/{index}.json", "{}", "result")

    threads = [threading.Thread(target=write, args=(index,)) for index in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=2)

    assert all(not thread.is_alive() for thread in threads)
    assert fake.max_active == 1



def test_copyable_chat_context_has_stream_route_but_no_credentials():
    from app.cloud_agent.streams import build_stream_chat_context

    context = build_stream_chat_context(
        {
            "id": "site_shop",
            "name": "Магазин",
            "site_url": "https://shop.example",
            "repository": "owner/shop-queue",
            "branch": "production",
            "token_enc": "not-included",
            "handler_key_enc": "not-included-either",
        },
        "owner/main-queue",
        "main",
    )
    assert "stream_id: site_shop" in context
    assert "owner/shop-queue" in context
    assert "production" in context
    assert "https://shop.example" in context
    assert "not-included" not in context
    assert "owner/shop-queue" in context
    assert "Рабочее хранилище очереди: owner/shop-queue" in context
    assert "Каталог инструкций: bootstrap/package/CHATGPT_INSTRUCTIONS/" in context
    assert "source_repository/source_branch" in context
    assert "dbnz1978-netizen/cloud-agent-app" not in context
    assert "Не изменяй" in context


def test_copyable_chat_context_resolves_primary_defaults():
    from app.cloud_agent.streams import build_stream_chat_context

    context = build_stream_chat_context(
        {"id": "main", "name": "Основной поток"},
        "owner/main-queue",
        "work",
    )
    assert "stream_id: main" in context
    assert "owner/main-queue" in context
    assert "Ветка очереди: work" in context



def test_additional_site_never_inherits_main_handler_key_for_a_different_domain():
    main_domain = "main.example"
    encoded = base64.b64encode(main_domain.encode()).decode().rstrip("=")
    main_key = f"header.{encoded}.signature"
    config = _cloud_config([{
        "id": "site_other",
        "name": "Другой сайт",
        "site_url": "https://other.example",
        "handler_key_enc": "",
    }])

    other = next(
        item for item in resolve_runtime_streams(
            config, "ghp_" + "p" * 35, (main_key, main_domain)
        )
        if item["id"] == "site_other"
    )
    assert other["handler_config"] == {}
    assert other["handler_config_error"] == ""
    assert main_key not in str(other["handler_config"])


def test_additional_stream_does_not_inherit_another_streams_hosting_key():
    main_domain = "shared.example"
    encoded = base64.b64encode(main_domain.encode()).decode().rstrip("=")
    main_key = f"header.{encoded}.signature"
    config = _cloud_config([{
        "id": "site_same",
        "name": "Дополнительная очередь того же сайта",
        "site_url": "https://shared.example",
        "handler_key_enc": "",
    }])

    same = next(
        item for item in resolve_runtime_streams(
            config, "ghp_" + "p" * 35, (main_key, main_domain)
        )
        if item["id"] == "site_same"
    )
    assert same["handler_config"] == {}
    assert same["handler_config_error"] == ""


def test_site_url_without_hosting_key_keeps_github_queue_available():
    config = _cloud_config([{
        "id": "site_without_key",
        "name": "Сайт без хостингового ключа",
        "site_url": "https://site-without-key.example",
    }])

    stream = next(
        item for item in resolve_runtime_streams(config, "ghp_" + "p" * 35)
        if item["id"] == "site_without_key"
    )
    assert stream["handler_config"] == {}
    assert stream["handler_config_error"] == ""
    assert stream["project_domain"] == "site-without-key.example"


def test_hosting_key_without_site_url_derives_domain_and_handler_url():
    domain = "key-only.example"
    encoded = base64.b64encode(domain.encode()).decode().rstrip("=")
    key = f"header.{encoded}.signature"
    config = _cloud_config([{
        "id": "site_key_only",
        "name": "Сайт только с ключом",
        "site_url": "",
        "site_key_enc": protect_secret(key),
    }])

    stream = next(
        item for item in resolve_runtime_streams(config, "ghp_" + "p" * 35)
        if item["id"] == "site_key_only"
    )
    assert stream["site_url"] == ""
    assert stream["handler_config"]["api_key"] == key
    assert stream["handler_config"]["domain"] == domain
    assert stream["project_domain"] == domain

def test_stream_normalization_does_not_migrate_legacy_updater_key():
    encoded = base64.b64encode(b"updater.example").decode("ascii")
    updater_key = f'{"d" * 64}.{encoded}.{"e" * 64}'
    config = _cloud_config([{
        "id": "site_updater",
        "name": "Сайт с прежним ключом",
        "site_url": "https://updater.example",
        "updater_key_enc": protect_secret(updater_key),
    }])
    record = next(
        item for item in normalize_stream_records(config)
        if item["id"] == "site_updater"
    )
    assert record["site_key_enc"] == ""
    assert "updater_key_enc" not in record



def test_legacy_v1_and_v2_jobs_without_stream_id_keep_the_old_primary_route():
    streams = [
        {"id": "default", "legacy_ids": ["main"], "name": "Рабочий поток"},
        {"id": "site_shop", "legacy_ids": [], "name": "Магазин"},
    ]

    assert route_job_stream(streams, {
        "schema": "chat-cloud-job/v1", "job_id": "old-v1",
    })["id"] == "default"
    assert route_job_stream(streams, {
        "schema": "chat-cloud-job/v2", "job_id": "old-v2",
    })["id"] == "default"
    assert route_job_stream(streams, {
        "schema": "chat-cloud-job/v2", "job_id": "explicit",
        "stream_id": "site_shop",
    })["id"] == "site_shop"


def test_new_job_schemas_without_stream_id_are_not_guessed_when_streams_share_a_repo():
    streams = [
        {"id": "default", "legacy_ids": ["main"], "name": "Рабочий поток"},
        {"id": "site_shop", "legacy_ids": [], "name": "Магазин"},
    ]
    for schema in ("chat-cloud-job/v3", "chat-cloud-job/v4"):
        with pytest.raises(ValueError, match="stream_id"):
            route_job_stream(streams, {"schema": schema, "job_id": "ambiguous"})


def test_legacy_job_without_stream_id_uses_only_stream_when_repository_is_unambiguous():
    streams = [{"id": "site_shop", "legacy_ids": [], "name": "Магазин"}]
    assert route_job_stream(
        streams, {"schema": "chat-cloud-job/v4", "job_id": "single"}
    )["id"] == "site_shop"
