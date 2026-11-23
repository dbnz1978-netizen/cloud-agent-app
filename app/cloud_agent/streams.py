from __future__ import annotations

import re
from urllib.parse import urlsplit

from app.core.secret_store import unprotect_secret
from app.sandbox.bootstrap import extract_domain

STREAM_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,47}$")
REPOSITORY_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_BRANCH_FORBIDDEN = set(" ~^:?*[\\")


def validate_stream_id(value: object) -> str:
    value = str(value or "").strip().lower()
    if not STREAM_ID_RE.fullmatch(value):
        raise ValueError("ID потока должен содержать 1–48 символов: латинские буквы, цифры, точку, дефис или подчёркивание.")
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


def normalize_stream_records(cloud_cfg: dict) -> list[dict]:
    """Validate independent stream records, with a read-only bridge for legacy root settings."""
    legacy_repository = str(cloud_cfg.get("repository") or "").strip()
    legacy_branch = str(cloud_cfg.get("branch") or "main").strip() or "main"
    legacy_token = str(cloud_cfg.get("token_enc") or "").strip()
    legacy_site_url = str(cloud_cfg.get("main_site_url") or "").strip()
    raw_streams = cloud_cfg.get("streams") or []
    if not isinstance(raw_streams, list):
        raise ValueError("Список потоков должен быть массивом.")

    result: list[dict] = []
    seen: set[str] = set()
    has_legacy_stream = any(
        isinstance(item, dict) and str(item.get("id") or "").strip().lower() == "main"
        for item in raw_streams
    )
    has_default_stream = any(
        isinstance(item, dict) and str(item.get("id") or "").strip().lower() == "default"
        for item in raw_streams
    )
    if legacy_repository and legacy_token and not has_legacy_stream:
        legacy_id = "legacy_main" if has_default_stream else "default"
        result.append({
            "id": legacy_id, "legacy_ids": ["main"],
            "name": "Рабочий поток", "site_url": legacy_site_url,
            "repository": legacy_repository, "branch": legacy_branch,
            "token_enc": legacy_token, "site_key_enc": "", "enabled": True,
        })
        seen.add(legacy_id)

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
        repo_override = validate_repository(item.get("repository"), allow_empty=True)
        repository = repo_override or legacy_repository
        branch_override = validate_branch(item.get("branch"), allow_empty=True)
        branch = branch_override or (legacy_branch if repository and repository == legacy_repository else "")
        individual_token_enc = str(item.get("token_enc") or "").strip()
        token_enc = individual_token_enc or legacy_token
        raw_aliases = item.get("legacy_ids")
        legacy_ids = (
            [str(value) for value in raw_aliases if str(value).strip()]
            if isinstance(raw_aliases, (list, tuple, set)) else []
        )
        record = {
            "id": stream_id,
            "legacy_ids": legacy_ids,
            "name": name,
            "site_url": site_url,
            "site_hostname": hostname,
            "repository": repository,
            "branch": branch,
            "token_enc": token_enc,
            "token_source": "individual" if individual_token_enc else ("primary" if legacy_token else ""),
            "site_key_enc": str(item.get("site_key_enc") or "").strip(),
            "enabled": bool(item.get("enabled", True)),
        }
        # Retain only explicit app-owned repository metadata needed by safe deletion.
        for metadata_key in ("created_by_app", "repository_id", "repository_owner"):
            if metadata_key in item:
                record[metadata_key] = item[metadata_key]
        result.append(record)
    return result


def resolve_runtime_streams(
    cloud_cfg: dict,
    primary_token: str = "",
    main_handler: tuple[str, str] | None = None,
) -> list[dict]:
    """Resolve all independent streams. Legacy root credentials are migration-only fallbacks."""
    main_key, main_domain = main_handler or ("", "")
    records = normalize_stream_records(cloud_cfg)
    result: list[dict] = []
    for record in records:
        token_error = ""
        try:
            token = (
                unprotect_secret(record["token_enc"]).strip()
                if record.get("token_enc")
                else str(primary_token or "").strip()
            )
        except Exception:
            token = ""
            token_error = "Не удалось расшифровать GitHub Token этого потока."
        if not token and not token_error:
            token_error = "Для этого потока не задан GitHub Token."

        handler_error = ""
        key = ""
        domain = ""
        try:
            if record.get("site_key_enc"):
                key = unprotect_secret(record["site_key_enc"]).strip()
                if not key:
                    raise ValueError("Единый ключ хостинга пуст.")
                domain = extract_domain(key)
                if record.get("site_hostname") and domain != record["site_hostname"]:
                    raise ValueError("Домен ключа хостинга не совпадает с адресом сайта.")
            elif (
                main_key and main_domain and record.get("site_hostname")
                and record["site_hostname"] == str(main_domain).lower()
                and "main" in (record.get("legacy_ids") or [])
            ):
                # One-time compatibility for an older config before it is migrated.
                key = main_key
                domain = str(main_domain).lower()
        except Exception:
            key = ""
            domain = ""
            handler_error = (
                "Единый ключ хостинга этого потока не удалось проверить. "
                "Серверные операции для этого потока отключены."
            )
        project_domain = domain or str(record.get("site_hostname") or "")
        repository = str(record.get("repository") or "").strip()
        branch = str(record.get("branch") or "").strip()
        result.append({
            **record,
            "repository": repository,
            "branch": branch,
            "token": token,
            "token_source": str(record.get("token_source") or ("individual" if record.get("token_enc") else ("primary" if token else ""))),
            "credential_error": token_error,
            "handler_config_error": handler_error,
            "project_domain": project_domain,
            "handler_config": (
                {"api_key": key, "domain": domain, "url": f"https://{domain}/cloud-agent/handler.php"}
                if key else {}
            ),
        })
    return [stream for stream in result if stream.get("enabled", True)]


def route_stream(
    streams_in_source: list[dict],
    requested_stream_id: object,
    *,
    legacy_fallback: bool = False,
) -> dict:
    requested = str(requested_stream_id or "").strip()
    if requested:
        for stream in streams_in_source:
            aliases = {str(value) for value in (stream.get("legacy_ids") or [])}
            if stream.get("id") == requested or requested in aliases:
                return stream
        raise ValueError(f"Поток {requested} не подключён к этому репозиторию и ветке.")
    if legacy_fallback:
        # Old v1/v2 jobs were published before stream_id existed. When they
        # share a repository with newer streams, keep their original owner:
        # the ordinary stream that inherited the old "main" alias.
        for stream in streams_in_source:
            aliases = {str(value) for value in (stream.get("legacy_ids") or [])}
            if "main" in aliases:
                return stream
    if len(streams_in_source) == 1:
        return streams_in_source[0]
    raise ValueError("Для этой записи необходимо указать stream_id: в репозитории несколько потоков.")


def route_job_stream(streams_in_source: list[dict], job: object) -> dict:
    """Route a job, retaining the old primary route only for legacy schemas."""
    if not isinstance(job, dict):
        raise ValueError("JSON задания должен быть объектом.")
    requested = job.get("stream_id")
    schema = str(job.get("schema") or "").strip().lower()
    legacy_fallback = (
        not str(requested or "").strip()
        and schema in {"chat-cloud-job/v1", "chat-cloud-job/v2"}
    )
    return route_stream(
        streams_in_source, requested, legacy_fallback=legacy_fallback
    )


def build_stream_chat_context(
    stream: dict,
    primary_repository: str = "",
    primary_branch: str = "",
) -> str:
    """Create safe, copyable workspace routing context without credentials."""
    stream_id = str(stream.get("id") or "default").strip()
    name = str(stream.get("name") or stream_id).strip()
    site_url = str(stream.get("site_url") or "").strip()
    repository = str(stream.get("repository") or primary_repository).strip()
    branch = str(stream.get("branch") or "").strip() or (
        primary_branch if repository == primary_repository and primary_branch else "(default branch)"
    )
    if not repository:
        raise ValueError("Для потока не указан GitHub-репозиторий.")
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
        "Во всех новых заданиях chat-cloud-job/v2 обязательно указывай stream_id.",
        "Публикуй inbox/<job_id>.json и входные файлы только в указанный репозиторий и ветку.",
        "Статусы running/results/completed и файлы artifacts получай из той же очереди.",
        "Каталог bootstrap/package/CHATGPT_INSTRUCTIONS/ только читай; его обновляет Cloud Agent из проверенного комплекта приложения.",
        "Не изменяй служебные каталоги и файлы, которыми управляет Cloud Agent.",
        "Не запрашивай и не помещай в задание ключ доступа или ключ PHP-обработчика: они хранятся локально в Cloud Agent.",
        "Ключи и cookies сайта не выводи в отчёты и логи.",
    ])
    return "\n".join(lines)
