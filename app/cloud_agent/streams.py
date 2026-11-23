from __future__ import annotations

import re
from urllib.parse import urlsplit

from app.core.secret_store import protect_secret, unprotect_secret
from app.sandbox.bootstrap import extract_domain

STREAM_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,47}$")
REPOSITORY_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_BRANCH_FORBIDDEN = set(" ~^:?*[\\\\")
LEGACY_MAIN_STREAM_ID = "legacy_main"


def validate_stream_id(value: object) -> str:
    value = str(value or "").strip().lower()
    if not STREAM_ID_RE.fullmatch(value) or value == "main":
        raise ValueError("ID потока должен содержать 1–48 символов; значение main зарезервировано для миграции старых заданий.")
    return value


def validate_repository(value: object, *, allow_empty: bool = False) -> str:
    value = str(value or "").strip()
    if not value and allow_empty:
        return ""
    if not REPOSITORY_RE.fullmatch(value):
        raise ValueError("Репозиторий должен быть в формате owner/repository.")
    return value


def validate_branch(value: object, *, allow_empty: bool = True) -> str:
    value = str(value or "").strip()
    if not value and allow_empty:
        return ""
    if (len(value) > 255 or value.startswith("/") or value.endswith("/")
            or "//" in value or ".." in value or "@{" in value or value.endswith(".")
            or value.endswith(".lock") or any(c in _BRANCH_FORBIDDEN or ord(c) < 32 for c in value)):
        raise ValueError("Указано недопустимое имя ветки Git.")
    return value


def site_hostname(value: object) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if len(raw) > 2048:
        raise ValueError("Адрес сайта слишком длинный.")
    parsed = urlsplit(raw if "://" in raw else "https://" + raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Адрес сайта должен быть корректным HTTP(S)-адресом.")
    try:
        return parsed.hostname.rstrip(".").encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise ValueError("Некорректное доменное имя сайта.") from exc


def migrate_legacy_stream_records(
    cloud_cfg: dict,
    main_handler: tuple[str, str] | None = None,
) -> list[dict]:
    """Convert the former primary connection into ordinary, independent stream records.

    Legacy repository/token settings are retained in the local config for rollback,
    but new runtime code consumes only the resulting stream records.
    """
    config = cloud_cfg if isinstance(cloud_cfg, dict) else {}
    primary_repository = validate_repository(config.get("repository"), allow_empty=True)
    primary_branch = validate_branch(config.get("branch") or "main", allow_empty=False)
    primary_token_enc = str(config.get("token_enc") or "").strip()
    main_key, main_domain = main_handler or ("", "")
    main_domain = str(main_domain or "").strip().lower()
    if not main_domain and main_key:
        try:
            main_domain = extract_domain(main_key)
        except Exception:
            main_domain = ""

    raw_records = config.get("streams") or []
    if not isinstance(raw_records, list):
        raw_records = []
    records: list[dict] = []
    legacy_record_exists = False

    for raw in raw_records:
        if not isinstance(raw, dict):
            continue
        record = dict(raw)
        stream_id = str(record.get("id") or "").strip().lower()
        if stream_id == "main":
            stream_id = LEGACY_MAIN_STREAM_ID
            record["id"] = LEGACY_MAIN_STREAM_ID
            record["migrated_from_main"] = True
        if stream_id == LEGACY_MAIN_STREAM_ID:
            legacy_record_exists = True

        repository = str(record.get("repository") or "").strip()
        if not repository and primary_repository:
            repository = primary_repository
            record["repository"] = repository
        if not str(record.get("branch") or "").strip() and repository == primary_repository and primary_branch:
            record["branch"] = primary_branch
        if not str(record.get("token_enc") or "").strip() and primary_token_enc:
            record["token_enc"] = primary_token_enc

        if main_key and not str(record.get("site_key_enc") or "").strip():
            try:
                record_domain = site_hostname(record.get("site_url"))
            except ValueError:
                record_domain = ""
            if record_domain and record_domain == main_domain:
                try:
                    record["site_key_enc"] = protect_secret(main_key)
                except Exception:
                    # Preserve the stream even when the legacy key cannot be copied.
                    pass
        records.append(record)

    # A configured legacy primary connection represents a real queue and may
    # already contain outstanding jobs. Keep it as a normal, separately routed
    # stream so old inbox items remain available after the UI loses the main row.
    if primary_repository and primary_token_enc and not legacy_record_exists:
        site_url = str(config.get("main_site_url") or "").strip()
        if not site_url and main_domain:
            site_url = f"https://{main_domain}"
        key_enc = ""
        if main_key:
            try:
                key_enc = protect_secret(main_key)
            except Exception:
                key_enc = ""
        records.insert(0, {
            "id": LEGACY_MAIN_STREAM_ID,
            "name": "Перенесённый рабочий поток",
            "site_url": site_url,
            "repository": primary_repository,
            "branch": primary_branch,
            "token_enc": primary_token_enc,
            "site_key_enc": key_enc,
            "enabled": True,
            "migrated_from_main": True,
        })
    return records


def normalize_stream_records(cloud_cfg: dict) -> list[dict]:
    raw_streams = cloud_cfg.get("streams") or []
    if not isinstance(raw_streams, list):
        raise ValueError("Список потоков должен быть массивом.")
    result: list[dict] = []
    seen: set[str] = set()
    for index, item in enumerate(raw_streams, 1):
        if not isinstance(item, dict):
            raise ValueError(f"Параметры потока №{index} имеют неверный формат.")
        stream_id = validate_stream_id(item.get("id"))
        if stream_id in seen:
            raise ValueError(f"ID потока {stream_id} повторяется.")
        seen.add(stream_id)
        name = str(item.get("name") or "").strip()
        if not name or len(name) > 100:
            raise ValueError(f"Для потока {stream_id} нужно указать название длиной до 100 символов.")
        site_url = str(item.get("site_url") or "").strip()
        hostname = site_hostname(site_url)
        repository = validate_repository(item.get("repository"))
        branch = validate_branch(item.get("branch"), allow_empty=True)
        result.append({
            "id": stream_id,
            "name": name,
            "site_url": site_url,
            "site_hostname": hostname,
            "repository": repository,
            "branch": branch,
            "token_enc": str(item.get("token_enc") or "").strip(),
            "site_key_enc": str(item.get("site_key_enc") or "").strip(),
            "enabled": bool(item.get("enabled", True)),
            "created_by_app": bool(item.get("created_by_app", False)),
            "repository_id": int(item.get("repository_id") or 0),
            "repository_owner": str(item.get("repository_owner") or ""),
            "migrated_from_main": bool(item.get("migrated_from_main", False)),
        })
    return result


def resolve_runtime_streams(
    cloud_cfg: dict,
    primary_token: str = "",
    main_handler: tuple[str, str] | None = None,
) -> list[dict]:
    """Resolve only ordinary stream records; no implicit global-token inheritance."""
    migrated = migrate_legacy_stream_records(cloud_cfg, main_handler)
    runtime_config = dict(cloud_cfg or {})
    runtime_config["streams"] = migrated
    result: list[dict] = []
    for record in normalize_stream_records(runtime_config):
        token_error = ""
        try:
            token = unprotect_secret(record["token_enc"]).strip() if record["token_enc"] else ""
            if not token:
                token_error = "Для этого потока не задан индивидуальный GitHub Token."
        except Exception:
            token = ""
            token_error = "Не удалось расшифровать индивидуальный GitHub Token этого потока."

        handler_error = ""
        key = ""
        domain = ""
        try:
            if record["site_key_enc"]:
                key = unprotect_secret(record["site_key_enc"]).strip()
                if not key:
                    raise ValueError("Единый ключ хостинга пуст.")
                domain = extract_domain(key)
                if record["site_hostname"] and domain != record["site_hostname"]:
                    raise ValueError("Домен ключа хостинга не совпадает с адресом сайта.")
        except Exception:
            key = ""
            domain = ""
            handler_error = (
                "Единый ключ хостинга этого потока не удалось проверить. "
                "Серверные операции для этого потока отключены."
            )
        project_domain = domain or record["site_hostname"]
        result.append({
            **record,
            "token": token,
            "token_source": "individual",
            "credential_error": token_error,
            "handler_config_error": handler_error,
            "project_domain": project_domain,
            "handler_config": (
                {"api_key": key, "domain": domain, "url": f"https://{domain}/cloud-agent/handler.php"}
                if key else {}
            ),
        })
    return [stream for stream in result if stream.get("enabled", True)]


def route_stream(streams_in_source: list[dict], requested_stream_id: object, *, legacy_fallback: bool = False) -> dict:
    requested = str(requested_stream_id or "").strip()
    if requested:
        # Jobs written before the primary-stream migration keep working.
        if requested == "main":
            requested = LEGACY_MAIN_STREAM_ID
        for stream in streams_in_source:
            if stream["id"] == requested:
                return stream
        raise ValueError(f"Поток {requested} не подключён к этому репозиторию и ветке.")
    if legacy_fallback:
        for stream in streams_in_source:
            if stream["id"] == LEGACY_MAIN_STREAM_ID:
                return stream
    if len(streams_in_source) == 1:
        return streams_in_source[0]
    raise ValueError("Для этого репозитория необходимо указать stream_id в JSON задания.")


def stream_id_matches(stream: dict, requested_stream_id: object) -> bool:
    requested = str(requested_stream_id or "").strip()
    active = str(stream.get("id") or "").strip()
    return not requested or requested == active or (
        requested == "main" and active == LEGACY_MAIN_STREAM_ID
    )


def build_stream_chat_context(
    stream: dict,
    primary_repository: str = "",
    primary_branch: str = "main",
) -> str:
    """Create safe, copyable workspace routing context without credentials."""
    stream_id = str(stream.get("id") or "").strip()
    if not stream_id:
        raise ValueError("У потока отсутствует идентификатор.")
    name = str(stream.get("name") or stream_id).strip()
    site_url = str(stream.get("site_url") or "").strip()
    repository = validate_repository(stream.get("repository"))
    branch = str(stream.get("branch") or "").strip() or "(default branch)"
    lines = [
        "Актуальные рабочие инструкции и очередь Cloud Agent находятся в одном рабочем хранилище:",
        f"Репозиторий: {repository}",
        f"Ветка: {branch}",
        "Каталог инструкций: bootstrap/package/CHATGPT_INSTRUCTIONS/",
        "Перед новой задачей прочитай manifest.json именно из указанного репозитория и ветки. "
        "Проверь schema, instruction_version, source_repository/source_branch, размер и SHA-256 каждого документа; "
        "source_repository и source_branch должны соответствовать выбранному рабочему репозиторию и ветке.",
        "Затем прочитай START_HERE.md и остальные обязательные документы из того же каталога и той же ветки. "
        "Не обращайся к старому фиксированному репозиторию инструкций, не используй инструкции из истории или памяти вместо актуальных файлов.",
        "ИИ-ассистент должен иметь право чтения выбранного рабочего хранилища. "
        "Локальный ключ доступа Cloud Agent не передаётся ИИ-ассистенту и не заменяет это разрешение.",
        "Не запрашивай у пользователя токены и не помещай секреты в JSON-задания.",
        "",
        "Для этого диалога используй следующий рабочий поток Cloud Agent:",
        f"Название: {name}",
        f"stream_id: {stream_id}",
        f"Рабочее хранилище очереди: {repository}",
        f"Ветка очереди: {branch}",
    ]
    if site_url:
        lines.append(f"Сайт: {site_url}")
    lines.extend([
        "",
        "Во всех заданиях chat-cloud-job/v2 обязательно указывай stream_id.",
        "Публикуй inbox/<job_id>.json и входные файлы только в указанный репозиторий и ветку.",
        "Статусы running/results/completed и файлы artifacts получай из той же очереди.",
        "Каталог bootstrap/package/CHATGPT_INSTRUCTIONS/ только читай; его обновляет Cloud Agent из проверенного комплекта приложения.",
        "Не изменяй служебные каталоги и файлы, которыми управляет Cloud Agent.",
        "Не запрашивай и не помещай в задание ключ доступа или ключ PHP-обработчика: они хранятся локально в Cloud Agent.",
        "Ключи и cookies сайта не выводи в отчёты и логи.",
    ])
    return "\n".join(lines)
