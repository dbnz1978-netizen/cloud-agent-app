from __future__ import annotations

import base64
import threading
import time

import pytest

from app.cloud_agent.agent import _RepositoryWriteGuard, CloudAgent
from app.cloud_agent.streams import LEGACY_MAIN_STREAM_ID, migrate_legacy_stream_records, normalize_stream_records, resolve_runtime_streams, route_stream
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
    assert shop["token_source"] == "individual"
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


def test_legacy_main_id_routes_to_migrated_stream_and_ambiguous_jobs_are_not_guessed():
    streams = [
        {"id": LEGACY_MAIN_STREAM_ID, "name": "Перенесённый рабочий поток"},
        {"id": "site_shop", "name": "Магазин"},
    ]
    with pytest.raises(ValueError, match="stream_id"):
        route_stream(streams, None)
    assert route_stream(streams, None, legacy_fallback=True)["id"] == LEGACY_MAIN_STREAM_ID
    assert route_stream(streams, "main")["id"] == LEGACY_MAIN_STREAM_ID


def test_single_stream_legacy_job_routes_to_the_only_stream():
    streams = [{"id": "site_shop", "name": "Магазин"}]
    assert route_stream(streams, "")["id"] == "site_shop"


def test_same_repository_requires_stream_id_when_no_main_stream_exists():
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


def test_stream_validation_rejects_duplicates_and_reserved_main_id():
    config = _cloud_config([
        {"id": "site_one", "name": "Первый"},
        {"id": "site_one", "name": "Дубликат"},
    ])
    with pytest.raises(ValueError, match="повторяется"):
        normalize_stream_records(config)

    config = _cloud_config([{"id": "main", "name": "Нельзя"}])
    with pytest.raises(ValueError, match="зарезервирован"):
        normalize_stream_records(config)


def test_disabled_stream_is_not_started():
    config = _cloud_config([{
        "id": "site_off",
        "name": "Отключённый",
        "enabled": False,
    }])
    streams = resolve_runtime_streams(config, "ghp_" + "p" * 35)
    assert [item["id"] for item in streams] == ["legacy_main"]


def test_stream_settings_save_does_not_change_update_token(tmp_path):
    store = ConfigStore(tmp_path / "config.json")
    updater_token = protect_secret("updater-token-stays-separate")
    store.save({"updates": {"access_token_enc": updater_token}})
    store.save({"cloud_agent": {
        "streams": [{"id": "site_one", "name": "Сайт 1"}],
        "max_concurrent_jobs": 3,
    }})

    loaded = store.snapshot()
    assert loaded["updates"]["access_token_enc"] == updater_token
    assert loaded["cloud_agent"]["max_concurrent_jobs"] == 3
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


def test_copyable_chat_context_uses_only_the_selected_stream_coordinates():
    from app.cloud_agent.streams import build_stream_chat_context

    context = build_stream_chat_context({
        "id": "site_shop",
        "name": "Магазин",
        "repository": "owner/shop-queue",
        "branch": "work",
    })
    assert "stream_id: site_shop" in context
    assert "owner/shop-queue" in context
    assert "Ветка очереди: work" in context
    assert "Основной поток" not in context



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


def test_additional_stream_may_reuse_main_handler_only_for_exact_same_domain():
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
    assert same["handler_config"]["api_key"] == main_key
    assert same["handler_config"]["domain"] == main_domain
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



def test_migration_converts_old_global_connection_to_an_ordinary_stream():
    legacy_token = "ghp_" + "m" * 35
    config = _cloud_config([])
    records = migrate_legacy_stream_records(config)
    migrated = next(item for item in records if item["id"] == LEGACY_MAIN_STREAM_ID)
    assert migrated["repository"] == "owner/main-queue"
    assert migrated["branch"] == "main"
    from app.core.secret_store import unprotect_secret
    assert unprotect_secret(migrated["token_enc"]) == legacy_token
    assert migrated["migrated_from_main"] is True


def test_migration_preserves_existing_secondary_stream_credentials():
    secondary_token = "github_pat_" + "s" * 40
    config = _cloud_config([{
        "id": "site_shop",
        "name": "Магазин",
        "repository": "owner/shop-queue",
        "branch": "production",
        "token_enc": protect_secret(secondary_token),
        "enabled": True,
    }])
    records = migrate_legacy_stream_records(config)
    shop = next(item for item in records if item["id"] == "site_shop")
    assert shop["repository"] == "owner/shop-queue"
    assert shop["branch"] == "production"
    assert shop["token_enc"] == protect_secret(secondary_token)


def test_legacy_main_stream_id_is_migrated_in_place_without_duplicate():
    config = _cloud_config([{
        "id": "main",
        "name": "Основной поток",
        "repository": "owner/main-queue",
        "branch": "main",
        "token_enc": protect_secret("ghp_" + "m" * 35),
        "enabled": True,
    }])
    records = migrate_legacy_stream_records(config)
    assert [item["id"] for item in records] == [LEGACY_MAIN_STREAM_ID]
