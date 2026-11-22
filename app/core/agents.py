from __future__ import annotations

import re
import unicodedata


AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,47}$")
STREAM_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,47}$")

# Only operations implemented by the installed declarative task dispatcher are
# exposed in the visual builder. Adding a label here never creates a fake tool:
# the execution side must also understand and enforce every listed operation.
TASK_CATALOG = {
    "system.capabilities": ("Возможности исполнителя", "Показать реально поддерживаемые операции и лимиты."),
    "filesystem.list": ("Список файлов", "Просматривать содержимое папок без перехода по ссылкам."),
    "filesystem.find": ("Поиск файлов", "Искать файлы и папки по шаблону имени."),
    "filesystem.stat": ("Свойства файла", "Получать тип, размер и дату изменения."),
    "filesystem.hash": ("Контрольная сумма", "Вычислять SHA-256 обычного файла."),
    "filesystem.read_text": ("Чтение текста", "Читать текстовые файлы в пределах установленного лимита."),
    "filesystem.copy_to_output": ("Копирование в результаты", "Копировать исходный файл в папку результатов, не изменяя оригинал."),
    "filesystem.write_text": ("Создание текстового файла", "Создавать новые текстовые файлы в папке результатов."),
    "archive.inspect": ("Проверка ZIP", "Просматривать состав ZIP и проверять CRC."),
    "archive.extract": ("Распаковка ZIP", "Безопасно распаковывать ZIP в папку результатов."),
    "archive.create": ("Создание ZIP", "Создавать ZIP-архив из папки."),
}
DEFAULT_ALLOWED_TASKS = list(TASK_CATALOG)


def slugify_agent_id(value: object) -> str:
    """Create a readable, stable ASCII identifier from a user-facing name."""
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", text.strip().lower()).strip(".-_")
    slug = re.sub(r"-{2,}", "-", slug)[:40].strip(".-_")
    return slug if slug and slug[0].isalnum() else ("agent-" + (slug or "new"))[:48]


def normalize_agent_record(value: object) -> dict:
    if not isinstance(value, dict):
        raise ValueError("Профиль агента должен быть объектом.")
    agent_id = str(value.get("id") or "").strip().lower()
    if not AGENT_ID_RE.fullmatch(agent_id):
        raise ValueError("ID агента должен содержать 1–48 латинских букв, цифр, точек, дефисов или подчёркиваний.")
    name = str(value.get("name") or "").strip()
    if not name or len(name) > 100:
        raise ValueError(f"Для агента {agent_id} укажи название длиной до 100 символов.")
    role = str(value.get("role") or "").strip()
    if not role or len(role) > 200:
        raise ValueError(f"Для агента {agent_id} укажи роль длиной до 200 символов.")
    description = str(value.get("description") or "").strip()
    if len(description) > 1000:
        raise ValueError(f"Описание агента {agent_id} превышает 1000 символов.")
    instructions = str(value.get("instructions") or "").strip()
    if not instructions or len(instructions) > 30000:
        raise ValueError(f"Для агента {agent_id} нужны инструкции объёмом до 30 000 символов.")
    raw_tasks = value.get("allowed_tasks", DEFAULT_ALLOWED_TASKS)
    if not isinstance(raw_tasks, list):
        raise ValueError(f"Список операций агента {agent_id} имеет неверный формат.")
    allowed_tasks = []
    for item in raw_tasks:
        task_name = str(item or "").strip()
        if task_name not in TASK_CATALOG:
            raise ValueError(f"Агент {agent_id}: неизвестная операция {task_name!r}.")
        if task_name not in allowed_tasks:
            allowed_tasks.append(task_name)
    allow_python = bool(value.get("allow_python", False))
    if not allowed_tasks and not allow_python:
        raise ValueError(f"У агента {agent_id} должна быть разрешена хотя бы одна операция или выполнение Python.")
    raw_streams = value.get("stream_ids", [])
    if not isinstance(raw_streams, list):
        raise ValueError(f"Список потоков агента {agent_id} имеет неверный формат.")
    stream_ids = []
    for item in raw_streams:
        stream_id = str(item or "").strip().lower()
        if not STREAM_ID_RE.fullmatch(stream_id):
            raise ValueError(f"Агент {agent_id}: недопустимый ID рабочего потока {stream_id!r}.")
        if stream_id not in stream_ids:
            stream_ids.append(stream_id)
    try:
        timeout = int(value.get("max_timeout_seconds", 1800))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"Максимальное время агента {agent_id} задано неверно.") from exc
    if isinstance(value.get("max_timeout_seconds", 1800), bool) or not 10 <= timeout <= 86400:
        raise ValueError(f"Максимальное время агента {agent_id} должно быть от 10 секунд до 24 часов.")
    return {
        "id": agent_id,
        "name": name,
        "role": role,
        "description": description,
        "instructions": instructions,
        "allowed_tasks": allowed_tasks,
        "allow_python": allow_python,
        "stream_ids": stream_ids,
        "max_timeout_seconds": timeout,
        "enabled": bool(value.get("enabled", True)),
    }


def normalize_agent_records(cloud_cfg: dict) -> list[dict]:
    raw = cloud_cfg.get("agents") or []
    if not isinstance(raw, list):
        raise ValueError("Список агентов должен быть массивом.")
    if len(raw) > 100:
        raise ValueError("Можно создать не более 100 профилей агентов.")
    result = []
    seen = set()
    for item in raw:
        record = normalize_agent_record(item)
        if record["id"] in seen:
            raise ValueError(f"ID агента {record['id']} повторяется.")
        seen.add(record["id"])
        result.append(record)
    return result


def resolve_agent_for_job(cloud_cfg: dict, agent_id: object, stream_id: object, operation: str) -> dict | None:
    """Resolve a selected local profile and enforce its execution boundary.

    Jobs without agent_id retain the v1.7 compatibility path. New jobs that name
    an agent must use an existing, enabled profile assigned to the selected stream.
    """
    requested = str(agent_id or "").strip().lower()
    if not requested:
        return None
    if not AGENT_ID_RE.fullmatch(requested):
        raise ValueError("В задании указан недопустимый agent_id.")
    records = normalize_agent_records(cloud_cfg)
    profile = next((item for item in records if item["id"] == requested), None)
    if profile is None:
        raise ValueError(f"Агент {requested} не найден в локальном конструкторе.")
    if not profile["enabled"]:
        raise ValueError(f"Агент «{profile['name']}» отключён в приложении.")
    active_stream = str(stream_id or "main").strip().lower()
    if profile["stream_ids"] and active_stream not in profile["stream_ids"]:
        raise ValueError(f"Агент «{profile['name']}» не имеет доступа к потоку {active_stream}.")
    if operation == "python" and not profile["allow_python"]:
        raise ValueError(f"Агент «{profile['name']}» не имеет разрешения на выполнение произвольного Python-кода.")
    if operation not in {"task", "python"}:
        raise ValueError(f"Агент «{profile['name']}»: операция {operation!r} не поддерживается.")
    return profile


def build_agent_chat_prompt(profile: dict, streams: list[dict] | None = None) -> str:
    """Build a copyable ChatGPT instruction block with the local profile boundary."""
    agent = normalize_agent_record(profile)
    stream_records = list(streams or [])
    if agent["stream_ids"]:
        stream_records = [item for item in stream_records if str(item.get("id") or "main") in agent["stream_ids"]]
    stream_lines = [
        f"- {str(item.get('id') or 'main')}: {str(item.get('name') or item.get('id') or 'Основной поток')} "
        f"({str(item.get('site_url') or item.get('repository') or 'основное рабочее пространство')})"
        for item in stream_records
    ]
    if not stream_lines:
        stream_lines = ["- main: Основной поток (список дополнительных потоков пока не настроен)"]
    task_lines = [
        f"- {key}: {TASK_CATALOG[key][0]} — {TASK_CATALOG[key][1]}"
        for key in agent["allowed_tasks"]
    ]
    if not task_lines:
        task_lines = ["- Нет разрешённых JSON-операций."]
    python_rule = (
        "Выполнение Python-кода разрешено только при необходимости и только в локальной песочнице Cloud Agent. "
        "Для этого используй поддерживаемый формат chat-cloud-job/v2 с operation='python' и обязательно добавляй agent_id."
        if agent["allow_python"] else
        "Произвольный Python-код запрещён. Создавай только задания chat-cloud-job/v3 с operation='task'."
    )
    timeout_line = f"Запрашиваемый timeout_seconds не должен превышать {agent['max_timeout_seconds']}."
    return "\n".join([
        f"# Профиль Cloud Agent: {agent['name']}",
        f"agent_id: {agent['id']}",
        f"Роль: {agent['role']}",
        "",
        agent["description"],
        "",
        "## Твои специальные инструкции",
        agent["instructions"],
        "",
        "## Рабочие потоки, к которым разрешён доступ",
        *stream_lines,
        "",
        "## Разрешённые операции локального исполнителя",
        *task_lines,
        "",
        python_rule,
        timeout_line,
        "Каждое новое задание обязательно должно содержать верхнеуровневые поля agent_id и stream_id. "
        "Значение agent_id всегда должно быть ровно " + agent["id"] + ".",
        "Для JSON-заданий используй такую структуру:",
        '{',
        '  "schema": "chat-cloud-job/v3",',
        '  "job_id": "уникальный-id",',
        '  "agent_id": "' + agent["id"] + '",',
        '  "stream_id": "ID_НУЖНОГО_ПОТОКА",',
        '  "operation": "task",',
        '  "timeout_seconds": 1800,',
        '  "tasks": [{"id": "step1", "name": "filesystem.list", "parameters": {"path": "C:/путь"}}]',
        '}',
        "Не используй операции, которых нет в разрешённом списке. Не помещай пароли, API-ключи, GitHub-токены, cookies "
        "или ключи PHP-обработчиков в JSON-задания, код, имена файлов и отчёты. Секреты остаются в локальном хранилище Cloud Agent.",
        "При отсутствии доступа или инструмента сообщай об ограничении, не имитируй успешное выполнение."
    ])
