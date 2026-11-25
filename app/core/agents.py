from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timezone


AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,47}$")
AGENT_SECRET_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
AGENT_SECRET_REF_RE = re.compile(r"^vault:v1:[0-9a-f]{32}$")


def slugify_agent_id(value: object) -> str:
    """Create a readable, stable ASCII identifier from Russian or Latin names."""
    transliteration = str.maketrans({
        "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "yo",
        "ж": "zh", "з": "z", "и": "i", "й": "j", "к": "k", "л": "l", "м": "m",
        "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
        "ф": "f", "х": "h", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
        "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    })
    raw = str(value or "").strip().lower().translate(transliteration)
    ascii_text = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", ascii_text).strip(".-_")
    slug = re.sub(r"-{2,}", "-", slug)[:40].strip(".-_")
    return slug if slug and slug[0].isalnum() else ("agent-" + (slug or "new"))[:48]



def normalize_agent_secrets(value: object) -> list[dict]:
    """Validate local secret references without exposing their values."""
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 32:
        raise ValueError("У агента может быть не более 32 секретов.")
    result: list[dict] = []
    seen_names: set[str] = set()
    seen_refs: set[str] = set()
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("Запись секрета агента должна быть объектом.")
        name = str(item.get("name") or "").strip().upper()
        placeholder = str(item.get("placeholder") or "").strip()
        label = str(item.get("label") or name).strip()
        reference = str(item.get("reference") or "").strip()
        if not AGENT_SECRET_NAME_RE.fullmatch(name):
            raise ValueError("Имя секрета должно содержать заглавные латинские буквы, цифры и подчёркивания.")
        if placeholder != "{{" + name + "}}":
            raise ValueError(f"Кодовое слово для {name} должно быть " + "{{" + name + "}}.")
        if reference and not AGENT_SECRET_REF_RE.fullmatch(reference):
            raise ValueError(f"Для секрета {name} сохранена некорректная локальная зашифрованная ссылка.")
        if name in seen_names or (reference and reference in seen_refs):
            raise ValueError(f"Секрет {name} повторяется.")
        if len(label) > 120:
            raise ValueError(f"Название секрета {name} слишком длинное.")
        seen_names.add(name)
        if reference:
            seen_refs.add(reference)
        result.append({"name": name, "placeholder": placeholder, "label": label, "reference": reference})
    return result



def validate_agent_public_text(profile: dict, secret_values: list[str] | tuple[str, ...]) -> None:
    """Prevent local secret values from being copied into metadata sent to GitHub."""
    public_fields = (
        "name", "role", "description", "instructions",
    )
    public_text = "\n".join(str(profile.get(field) or "") for field in public_fields)
    for secret in secret_values:
        value = str(secret or "")
        if value and value in public_text:
            raise ValueError(
                "Описание или инструкция агента содержит настоящее значение секрета. "
                "Замени его кодовым словом вида {{SECRET_NAME}}."
            )


def normalize_agent_record(value: object) -> dict:
    """Normalize the agent's identity and instructions, not its execution rights."""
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
        raise ValueError(f"Для агента {agent_id} укажи специализацию длиной до 200 символов.")
    description = str(value.get("description") or "").strip()
    if len(description) > 1000:
        raise ValueError(f"Описание агента {agent_id} превышает 1000 символов.")
    instructions = str(value.get("instructions") or "").strip()
    if not instructions or len(instructions) > 30000:
        raise ValueError(f"Для агента {agent_id} нужны инструкции объёмом до 30 000 символов.")
    secrets = normalize_agent_secrets(value.get("secrets"))
    enabled = value.get("enabled", True)
    if type(enabled) is not bool:
        raise ValueError(f"Флаг enabled агента {agent_id} должен быть логическим значением.")
    return {
        "id": agent_id,
        "name": name,
        "role": role,
        "description": description,
        "instructions": instructions,
        "secrets": secrets,
        "enabled": enabled,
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



def normalize_agent_tombstones(value: object) -> list[dict]:
    """Validate durable deletion markers without retaining deleted profile data."""
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 10000:
        raise ValueError("Список отметок об удалении агентов должен содержать не более 10 000 записей.")
    latest: dict[str, dict] = {}
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("Отметка об удалении агента должна быть объектом.")
        agent_id = str(item.get("id") or "").strip().lower()
        deleted_at = str(item.get("deleted_at") or "").strip()
        if not AGENT_ID_RE.fullmatch(agent_id):
            raise ValueError("В отметке об удалении указан недопустимый ID агента.")
        if not deleted_at or len(deleted_at) > 64:
            raise ValueError(f"Для отметки об удалении агента {agent_id} нужна корректная дата.")
        try:
            datetime.fromisoformat(deleted_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"Для отметки об удалении агента {agent_id} нужна дата ISO 8601.") from exc
        previous = latest.get(agent_id)
        if previous is None or deleted_at > previous["deleted_at"]:
            latest[agent_id] = {"id": agent_id, "deleted_at": deleted_at}
    return [latest[key] for key in sorted(latest)]


def reconcile_agent_tombstones(
    existing: object,
    previous_agents: list[dict],
    current_agents: list[dict],
    *,
    deleted_at: str | None = None,
) -> list[dict]:
    """Add markers for deletions and clear them only after an explicit re-add."""
    markers = {item["id"]: item for item in normalize_agent_tombstones(existing)}
    previous_ids = {
        str(item.get("id") or "").strip().lower()
        for item in previous_agents if isinstance(item, dict)
    }
    current_ids = {
        str(item.get("id") or "").strip().lower()
        for item in current_agents if isinstance(item, dict)
    }
    timestamp = str(deleted_at or datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"))
    for agent_id in previous_ids - current_ids:
        if AGENT_ID_RE.fullmatch(agent_id):
            markers[agent_id] = {"id": agent_id, "deleted_at": timestamp}
    # Re-adding a profile is an explicit action and starts a fresh lifecycle.
    for agent_id in current_ids - previous_ids:
        markers.pop(agent_id, None)
    return [markers[key] for key in sorted(markers)]

def resolve_agent_for_job(
    cloud_cfg: dict,
    agent_id: object,
    stream_id: object = None,
    operation: str = "task",
) -> dict | None:
    """Resolve an agent. Per-agent tool and stream restrictions do not exist."""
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
    missing_secrets = [item["name"] for item in profile.get("secrets", []) if not item.get("reference")]
    if missing_secrets:
        raise ValueError(
            "Для агента не настроены секреты: " + ", ".join(missing_secrets)
            + ". Открой редактирование агента и введи ключи на этом компьютере."
        )
    if operation not in {"task", "python", "agent"}:
        raise ValueError(f"Формат задания {operation!r} не поддерживается исполнителем Cloud Agent.")
    return profile


def build_agent_chat_prompt(profile: dict, streams: list[dict] | None = None) -> str:
    """Create assistant instructions for an unrestricted specialist profile."""
    agent = normalize_agent_record(profile)
    stream_records = list(streams or [])
    stream_lines = [
        f"- {str(item.get('id') or 'main')}: {str(item.get('name') or item.get('id') or 'Основной поток')} "
        f"({str(item.get('site_url') or item.get('repository') or 'основное рабочее пространство')})"
        for item in stream_records
    ]
    if not stream_lines:
        stream_lines = ["- main: Основной поток"]
    lines = [
        f"# Профиль Cloud Agent: {agent['name']}",
        f"agent_id: {agent['id']}",
        f"Роль: {agent['role']}",
        "",
        agent["description"],
        "",
        "## Инструкции специалиста",
        agent["instructions"],
        "",
        "## Локальные секреты",
        *[
            f"- {item['label'] or item['name']}: кодовое слово {item['placeholder']}. "
            f"В локальном модуле обращайся к context['secrets'][{item['name']!r}]."
            for item in agent.get("secrets", [])
        ],
        "Настоящие значения секретов не находятся в общем каталоге и не должны попадать в JSON задания, "
        "исходный код, stdout/stderr или отчёты. Основной помощник передаёт только параметры; ключи подставляет локальный исполнитель.",
        "",
        "## Полномочия",
        "Выполняй поручения основного ИИ полностью. У этого профиля нет собственного списка разрешённых операций "
        "и нет персональных ограничений на рабочие потоки. Используй любые инструменты, операции и способы выполнения, "
        "которые доступны основному ИИ и текущей конфигурации Cloud Agent.",
        "Выбирай подходящий сайт или рабочий поток по содержанию конкретного задания. При необходимости используй "
        "Локальные сценарии в среде выполнения или структурированные задания диспетчера — выбирай способ, который лучше решает задачу.",
        "",
        "## Настроенные рабочие потоки",
        *stream_lines,
        "",
        "## Требования к заданиям",
        f'Каждое локальное задание должно содержать "agent_id": "{agent["id"]}" и правильный "stream_id".',
        "Для произвольного кода используй chat-cloud-job/v2 с operation='python'. "
        "Для структурированных операций используй chat-cloud-job/v3 с operation='task'.",
        "Не ограничивай себя перечнем операций профиля: такого перечня нет. При этом не выдумывай неподключённые "
        "возможности и проверяй результат выполнения.",
        "Общие настройки приложения — режим и ограничения песочницы, сетевой шлюз, Windows-права, доступность сайта "
        "и возможности серверного обработчика — продолжают действовать одинаково для всех агентов.",
        "Никогда не помещай пароли, API-ключи, токены доступа, cookies или ключи обработчиков в задания, код или отчёты. "
        "Секреты остаются в локальном хранилище Cloud Agent.",
    ]
    return "\n".join(lines)
