from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import uuid
from datetime import datetime, timezone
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



_BUNDLED_AGENT_ROOT = Path(__file__).resolve().parents[1] / "bundled_agents"
_BUILTIN_AGENT_MODULES = {
    "crazyrouter-image": {
        "sha256": "89620d9188861ed83073eb2d035495a59c205d6263f309b621df2400c6d637cd",
        "equivalent_sha256s": ("0e48b52172d3468b210c1861b93c5b95f0b3069d7c8a93556403903b681487a7",),
        "previous_sha256s": (
            "e00f8d2ebb7f080ffd1954c3ca3191879a431b22b8051368788b7e023e020b8f",
        ),
    },
}


def _builtin_agent_backup_root(agents_root: Path) -> Path:
    return agents_root.resolve().parent / "backups" / "builtin_agent_updates"


def _install_builtin_agent_module(
    agent_id: str,
    folder: Path,
    *,
    backup_root: Path,
) -> dict:
    """Install a bundled module, replacing only known stock hashes and preserving custom code."""
    specification = _BUILTIN_AGENT_MODULES.get(agent_id)
    if specification is None:
        return {"agent_id": agent_id, "status": "not_managed"}

    source_path = _BUNDLED_AGENT_ROOT / agent_id / "agent.py"
    if source_path.is_symlink() or not source_path.is_file():
        raise FileNotFoundError(f"Не найден встроенный модуль агента {agent_id}: {source_path}")
    source_bytes = source_path.read_bytes()
    source_sha256 = hashlib.sha256(source_bytes).hexdigest()
    expected_sha256 = str(specification.get("sha256") or "").lower()
    if source_sha256 != expected_sha256:
        raise ValueError(f"Контрольная сумма встроенного модуля {agent_id} не совпадает с релизом.")
    compile(source_bytes, str(source_path), "exec")

    target = folder / "agent.py"
    if folder.is_symlink():
        return {"agent_id": agent_id, "status": "preserved_symlink_workspace"}
    if target.is_symlink():
        return {"agent_id": agent_id, "status": "preserved_symlink"}
    if target.exists() and not target.is_file():
        return {"agent_id": agent_id, "status": "preserved_non_file"}

    current_sha256 = hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else ""
    recognized_current_hashes = {expected_sha256}
    recognized_current_hashes.update(
        str(value).lower()
        for value in specification.get("equivalent_sha256s", ())
        if isinstance(value, str)
    )
    if current_sha256 in recognized_current_hashes:
        return {"agent_id": agent_id, "status": "up_to_date", "sha256": current_sha256}

    previous_hashes = {
        str(value).lower()
        for value in specification.get("previous_sha256s", ())
        if isinstance(value, str)
    }
    backup_path = None
    if current_sha256:
        if current_sha256 not in previous_hashes:
            return {
                "agent_id": agent_id,
                "status": "custom_preserved",
                "current_sha256": current_sha256,
            }
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        backup_dir = backup_root / agent_id
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup_path = backup_dir / f"{timestamp}-agent.py.bak"
        shutil.copy2(target, backup_path)
        if hashlib.sha256(backup_path.read_bytes()).hexdigest() != current_sha256:
            backup_path.unlink(missing_ok=True)
            raise OSError(f"Резервная копия локального модуля {agent_id} не прошла SHA-256.")

    folder.mkdir(parents=True, exist_ok=True)
    temporary = folder / f".agent.py.{uuid.uuid4().hex}.tmp"
    try:
        with temporary.open("xb") as stream:
            stream.write(source_bytes)
            stream.flush()
            os.fsync(stream.fileno())
        if hashlib.sha256(temporary.read_bytes()).hexdigest() != expected_sha256:
            raise OSError(f"Временная копия модуля {agent_id} не прошла SHA-256.")
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)

    if hashlib.sha256(target.read_bytes()).hexdigest() != expected_sha256:
        raise OSError(f"Установленный модуль {agent_id} не прошёл итоговую SHA-256 проверку.")
    return {
        "agent_id": agent_id,
        "status": "updated" if backup_path else "installed",
        "sha256": expected_sha256,
        "backup_path": str(backup_path) if backup_path else None,
    }


def install_builtin_agent_modules(
    agent_ids: list[str] | tuple[str, ...] | set[str],
    *,
    root: Path | None = None,
) -> list[dict]:
    """Synchronize only first-party bundled modules for profiles already present locally."""
    agents_root = Path(root or AGENTS_ROOT).resolve()
    results = []
    seen = set()
    for raw_id in agent_ids or ():
        try:
            agent_id = _validate_agent_id(raw_id)
        except ValueError:
            continue
        if agent_id in seen or agent_id not in _BUILTIN_AGENT_MODULES:
            continue
        seen.add(agent_id)
        folder = agents_root / agent_id
        if folder.is_symlink():
            results.append({"agent_id": agent_id, "status": "preserved_symlink_workspace"})
            continue
        folder.mkdir(parents=True, exist_ok=True)
        results.append(_install_builtin_agent_module(
            agent_id,
            folder,
            backup_root=_builtin_agent_backup_root(agents_root),
        ))
    return results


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
    """Create an agent workspace and safely synchronize a known bundled stock module."""
    safe_id = _validate_agent_id(agent_id)
    agents_root = Path(root or AGENTS_ROOT).resolve()
    folder = agents_root / safe_id
    if folder.is_symlink():
        raise ValueError("Папка локального агента не может быть символической ссылкой.")
    folder.mkdir(parents=True, exist_ok=True)
    script = folder / "agent.py"
    if script.is_symlink():
        raise ValueError("Файл agent.py не может быть символической ссылкой.")
    if safe_id in _BUILTIN_AGENT_MODULES:
        _install_builtin_agent_module(
            safe_id,
            folder,
            backup_root=_builtin_agent_backup_root(agents_root),
        )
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
        "_agent_spec = _agent_importlib.spec_from_file_location('_cloud_agent_local_module', _agent_script)",
        "if _agent_spec is None or _agent_spec.loader is None:",
        "    raise RuntimeError('Could not load local agent module.')",
        "_agent_module = _agent_importlib.module_from_spec(_agent_spec)",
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
