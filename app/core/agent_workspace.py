from __future__ import annotations

import json
import re
from pathlib import Path

from app.core.paths import AGENTS_ROOT


_AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,47}$")

_AGENT_TEMPLATE = "\n".join([
    '"""Локальный модуль агента Cloud Agent.',
    'Этот файл хранится только на компьютере и не публикуется в GitHub.',
    'Cloud Agent вызывает функцию run(context); ChatGPT передаёт только JSON-параметры.',
    '',
    'context["parameters"] — параметры задания.',
    'context["secrets"]["DEEPSEEK_API_KEY"] — секрет по имени из формы агента.',
    'context["input_dir"] / context["output_dir"] — папки задания.',
    'context["job_id"] — идентификатор задания.',
    'context["stream"] — метаданные рабочего потока.',
    '"""',
    '',
    'def run(context: dict) -> dict:',
    '    """Выполни действие агента и верни сериализуемый результат."""',
    '    raise NotImplementedError("Открой локальную папку агента и реализуй run(context).")',
    '',
])


def _validate_agent_id(agent_id: object) -> str:
    value = str(agent_id or "").strip().lower()
    if not _AGENT_ID_RE.fullmatch(value):
        raise ValueError("Недопустимый ID агента.")
    return value


def agent_workspace_path(agent_id: object, *, root: Path | None = None) -> Path:
    safe_id = _validate_agent_id(agent_id)
    base = Path(root or AGENTS_ROOT).resolve()
    return base / safe_id


def agent_script_path(agent_id: object, *, root: Path | None = None) -> Path:
    return agent_workspace_path(agent_id, root=root) / "agent.py"


def ensure_agent_workspace(agent_id: object, *, root: Path | None = None) -> Path:
    """Create a local agent folder and starter module without overwriting user code."""
    folder = agent_workspace_path(agent_id, root=root)
    folder.mkdir(parents=True, exist_ok=True)
    script = folder / "agent.py"
    if script.is_symlink():
        raise ValueError("Файл agent.py не может быть символической ссылкой.")
    if not script.exists():
        temporary = folder / ".agent.py.tmp"
        temporary.write_text(_AGENT_TEMPLATE, encoding="utf-8")
        temporary.replace(script)
    if not script.is_file():
        raise ValueError("Путь agent.py не является обычным файлом.")
    return folder


def build_agent_runner_code(
    agent_id: object,
    parameters: dict,
    secrets: dict[str, str],
    *,
    job_id: str,
    input_dir: str,
    output_dir: str,
    stream: dict | None = None,
    root: Path | None = None,
) -> str:
    """Build a local-only runner that loads a pre-installed module, never ChatGPT code."""
    safe_id = _validate_agent_id(agent_id)
    base = Path(root or AGENTS_ROOT).resolve()
    script = agent_script_path(safe_id, root=base)
    if script.is_symlink() or not script.is_file():
        raise FileNotFoundError(
            f"Для агента {safe_id} не найден обычный локальный файл agents/{safe_id}/agent.py."
        )
    payload = {
        "agent_id": safe_id,
        "script_path": str(script.resolve()),
        "agents_root": str(base),
        "job_id": str(job_id),
        "parameters": parameters if isinstance(parameters, dict) else {},
        "secrets": {str(key): str(value) for key, value in (secrets or {}).items()},
        "input_dir": str(input_dir),
        "output_dir": str(output_dir),
        "stream": dict(stream or {}),
    }
    serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    literal = repr(serialized)
    return "\n".join([
        "import importlib.util as _agent_importlib",
        "import json as _agent_json",
        "import sys as _agent_sys",
        "from pathlib import Path as _AgentPath",
        f"_agent_payload = _agent_json.loads({literal})",
        "_agent_root = _AgentPath(_agent_payload['agents_root']).resolve()",
        "_agent_script_raw = _AgentPath(_agent_payload['script_path'])",
        "if _agent_script_raw.is_symlink():",
        "    raise RuntimeError('Agent module must not be a symlink.')",
        "_agent_script = _agent_script_raw.resolve(strict=True)",
        "_agent_script.relative_to(_agent_root)",
        "if not _agent_script.is_file():",
        "    raise RuntimeError('Agent module is not a regular file.')",
        "_agent_sys.path.insert(0, str(_agent_script.parent))",
        "_agent_spec = _agent_importlib.util.spec_from_file_location('_cloud_agent_local_module', _agent_script)",
        "if _agent_spec is None or _agent_spec.loader is None:",
        "    raise RuntimeError('Could not load local agent module.')",
        "_agent_module = _agent_importlib.util.module_from_spec(_agent_spec)",
        "_agent_spec.loader.exec_module(_agent_module)",
        "_agent_run = getattr(_agent_module, 'run', None)",
        "if not callable(_agent_run):",
        "    raise RuntimeError('Local agent module must define run(context).')",
        "_agent_context = {",
        "    'agent_id': _agent_payload['agent_id'],",
        "    'job_id': _agent_payload['job_id'],",
        "    'parameters': _agent_payload['parameters'],",
        "    'secrets': _agent_payload['secrets'],",
        "    'input_dir': _AgentPath(_agent_payload['input_dir']),",
        "    'output_dir': _AgentPath(_agent_payload['output_dir']),",
        "    'stream': _agent_payload['stream'],",
        "}",
        "_agent_result = _agent_run(_agent_context)",
        "print(_agent_json.dumps({'agent_result': _agent_result}, ensure_ascii=False, default=str, separators=(',', ':')))",
    ])
