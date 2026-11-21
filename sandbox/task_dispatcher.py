"""Declarative allow-listed task dispatcher for Cloud Agent.

JSON selects registered operations and supplies validated data. It never supplies
Python source, import names, shell commands, or callable expressions.
"""
from __future__ import annotations

import fnmatch
import hashlib
import os
import re
import shutil
import stat
import uuid
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

MAX_TEXT_BYTES = 256 * 1024
DEFAULT_TEXT_BYTES = 64 * 1024
MAX_ARCHIVE_FILES = 250
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_TOTAL_BYTES = 100 * 1024 * 1024
MAX_LIST_ENTRIES = 1000
MAX_TASKS = 32
CHUNK_SIZE = 1024 * 1024

_TASKS = {
    "system.capabilities": "Return supported operations and runtime limits.",
    "filesystem.list": "List a directory, optionally recursively, without following links.",
    "filesystem.find": "Find files and folders by a filename pattern.",
    "filesystem.stat": "Read metadata for one file or directory.",
    "filesystem.hash": "Calculate SHA-256 for one regular file.",
    "filesystem.read_text": "Read a bounded text file.",
    "filesystem.copy_to_output": "Copy one file into the task output folder; source remains unchanged.",
    "filesystem.write_text": "Create a new text file inside the task output folder.",
    "archive.inspect": "List ZIP contents and optionally verify CRC data.",
    "archive.extract": "Safely extract a bounded ZIP into the task output folder.",
    "archive.create": "Create a ZIP from a directory and save it into the task output folder.",
}
_SECRET_KEYS = {
    "api_key", "apikey", "secret", "password", "token", "authorization",
    "cookie", "set_cookie", "access_token", "refresh_token", "client_secret",
}


def _is_link(path: Path) -> bool:
    try:
        return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())
    except OSError:
        return True


def _reject_link_chain(path: Path) -> None:
    current = path
    while True:
        if _is_link(current):
            raise ValueError(f"Symlinks and junctions are not supported: {current}")
        if current.parent == current:
            break
        current = current.parent


def _require_object(value: object, label: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object.")
    return value


def _require_keys(value: dict, allowed: set[str], required: set[str], label: str) -> None:
    extra = set(value) - allowed
    missing = required - set(value)
    if extra:
        raise ValueError(f"Unknown {label} field(s): {', '.join(sorted(map(str, extra)))}")
    if missing:
        raise ValueError(f"Missing {label} field(s): {', '.join(sorted(missing))}")


def _text(value: object, label: str, limit: int = 4096) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string.")
    if len(value) > limit or any(ord(ch) < 32 and ch not in "\t\r\n" for ch in value):
        raise ValueError(f"{label} contains invalid characters or is too long.")
    return value.strip()


def _reject_secrets(value: object, location: str = "task") -> None:
    if isinstance(value, dict):
        for key, nested in value.items():
            normalized = str(key).strip().lower().replace("-", "_")
            if normalized in _SECRET_KEYS:
                raise ValueError(f"Secret-bearing field is not allowed in JSON tasks: {location}.{key}")
            _reject_secrets(nested, f"{location}.{key}")
    elif isinstance(value, list):
        for index, nested in enumerate(value):
            _reject_secrets(nested, f"{location}[{index}]")


def _resolve_source(raw: object, input_root: Path) -> Path:
    value = _text(raw, "path")
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        parts = PurePosixPath(value.replace("\\", "/")).parts
        if not parts or any(part in {"", ".", ".."} for part in parts):
            raise ValueError("Relative source paths cannot contain '.', '..' or empty components.")
        candidate = input_root.joinpath(*parts)
    _reject_link_chain(candidate)
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"Source path is unavailable: {value}") from exc
    if not resolved.exists():
        raise ValueError(f"Source path does not exist: {value}")
    return resolved


def _require_file(path: Path) -> int:
    try:
        info = path.lstat()
    except OSError as exc:
        raise ValueError(f"Cannot inspect file: {exc}") from exc
    if _is_link(path) or not stat.S_ISREG(info.st_mode):
        raise ValueError("The selected path is not a regular file.")
    return int(info.st_size)


def _safe_relative(value: object, label: str = "output_path") -> Path:
    raw = _text(value, label, limit=1024).replace("\\", "/")
    posix = PurePosixPath(raw)
    if posix.is_absolute() or re.match(r"^[A-Za-z]:", raw) or any(p in {"", ".", ".."} for p in posix.parts):
        raise ValueError(f"{label} must be a relative path without traversal.")
    reserved = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
    for part in posix.parts:
        if (part.endswith((" ", ".")) or any(ch in '<>:"|?*' or ord(ch) < 32 for ch in part)
                or part.split(".", 1)[0].upper() in reserved):
            raise ValueError(f"{label} contains an invalid Windows file name.")
    return Path(*posix.parts)


def _inside_output(output_root: Path, relative: Path) -> Path:
    root = output_root.resolve()
    destination = (root / relative).resolve(strict=False)
    if destination == root or root not in destination.parents:
        raise ValueError("Output path escapes the task output folder.")
    current = root
    for part in relative.parts:
        current = current / part
        if current.exists() and _is_link(current):
            raise ValueError("Output path contains a symlink or junction.")
    return destination


def _bounded_limit(value: object, label: str, minimum: int, maximum: int, default: int) -> int:
    if value is None:
        return default
    if type(value) is not int:
        raise ValueError(f"{label} must be an integer.")
    if not minimum <= value <= maximum:
        raise ValueError(f"{label} must be between {minimum} and {maximum}.")
    return value


def _list_directory(params: dict, input_root: Path) -> dict:
    _require_keys(params, {"path", "recursive", "max_entries"}, {"path"}, "parameters")
    source = _resolve_source(params["path"], input_root)
    if not source.is_dir():
        raise ValueError("filesystem.list path must be a directory.")
    recursive = params.get("recursive", False)
    if type(recursive) is not bool:
        raise ValueError("recursive must be a boolean.")
    limit = _bounded_limit(params.get("max_entries"), "max_entries", 1, MAX_LIST_ENTRIES, MAX_LIST_ENTRIES)
    entries: list[dict] = []
    links_skipped = 0
    truncated = False

    def add_item(item: Path, relative: str) -> bool:
        nonlocal links_skipped, truncated
        if _is_link(item):
            links_skipped += 1
            return False
        try:
            info = item.stat(follow_symlinks=False)
        except OSError:
            return False
        if len(entries) >= limit:
            truncated = True
            return True
        entries.append({
            "path": relative.replace("\\", "/"),
            "type": "directory" if stat.S_ISDIR(info.st_mode) else "file" if stat.S_ISREG(info.st_mode) else "other",
            "size_bytes": int(info.st_size) if stat.S_ISREG(info.st_mode) else None,
        })
        return False

    if recursive:
        for current, dirs, filenames in os.walk(source, followlinks=False):
            base = Path(current)
            safe_dirs = []
            for name in sorted(dirs, key=str.casefold):
                item = base / name
                if _is_link(item):
                    links_skipped += 1
                else:
                    safe_dirs.append(name)
                    if add_item(item, item.relative_to(source).as_posix()):
                        break
            dirs[:] = safe_dirs
            if truncated:
                break
            for name in sorted(filenames, key=str.casefold):
                if add_item(base / name, (base / name).relative_to(source).as_posix()):
                    break
            if truncated:
                break
    else:
        for item in sorted(source.iterdir(), key=lambda path: path.name.casefold()):
            if add_item(item, item.name):
                break
    return {"path": str(source), "entries": entries, "count": len(entries),
            "truncated": truncated, "links_skipped": links_skipped}


def _find(params: dict, input_root: Path) -> dict:
    _require_keys(params, {"path", "pattern", "recursive", "max_entries"}, {"path", "pattern"}, "parameters")
    source = _resolve_source(params["path"], input_root)
    if not source.is_dir():
        raise ValueError("filesystem.find path must be a directory.")
    pattern = _text(params["pattern"], "pattern", 200)
    recursive = params.get("recursive", True)
    if type(recursive) is not bool:
        raise ValueError("recursive must be a boolean.")
    limit = _bounded_limit(params.get("max_entries"), "max_entries", 1, MAX_LIST_ENTRIES, MAX_LIST_ENTRIES)
    entries: list[dict] = []
    truncated = False
    if recursive:
        for current, dirs, filenames in os.walk(source, followlinks=False):
            base = Path(current)
            dirs[:] = [name for name in dirs if not _is_link(base / name)]
            for name in sorted([*dirs, *filenames], key=str.casefold):
                item = base / name
                if _is_link(item) or not fnmatch.fnmatch(name.casefold(), pattern.casefold()):
                    continue
                if len(entries) >= limit:
                    truncated = True
                    break
                try:
                    info = item.stat(follow_symlinks=False)
                except OSError:
                    continue
                entries.append({
                    "path": item.relative_to(source).as_posix(),
                    "type": "directory" if stat.S_ISDIR(info.st_mode) else "file",
                    "size_bytes": int(info.st_size) if stat.S_ISREG(info.st_mode) else None,
                })
            if truncated:
                break
    else:
        for item in sorted(source.iterdir(), key=lambda path: path.name.casefold()):
            if _is_link(item) or not fnmatch.fnmatch(item.name.casefold(), pattern.casefold()):
                continue
            if len(entries) >= limit:
                truncated = True
                break
            info = item.stat(follow_symlinks=False)
            entries.append({
                "path": item.name, "type": "directory" if stat.S_ISDIR(info.st_mode) else "file",
                "size_bytes": int(info.st_size) if stat.S_ISREG(info.st_mode) else None,
            })
    return {"path": str(source), "pattern": pattern, "entries": entries,
            "count": len(entries), "truncated": truncated}


def _stat(params: dict, input_root: Path) -> dict:
    _require_keys(params, {"path"}, {"path"}, "parameters")
    source = _resolve_source(params["path"], input_root)
    info = source.stat()
    return {"path": str(source),
            "type": "directory" if source.is_dir() else "file" if source.is_file() else "other",
            "size_bytes": int(info.st_size), "modified_time_ns": int(info.st_mtime_ns)}


def _hash(params: dict, input_root: Path) -> dict:
    _require_keys(params, {"path"}, {"path"}, "parameters")
    source = _resolve_source(params["path"], input_root)
    size = _require_file(source)
    if size > MAX_FILE_BYTES:
        raise ValueError("File exceeds the 50 MiB task file limit.")
    digest = hashlib.sha256()
    with source.open("rb") as stream:
        for chunk in iter(lambda: stream.read(CHUNK_SIZE), b""):
            digest.update(chunk)
    return {"path": str(source), "size_bytes": size, "sha256": digest.hexdigest()}


def _read_text(params: dict, input_root: Path) -> dict:
    _require_keys(params, {"path", "encoding", "max_bytes"}, {"path"}, "parameters")
    source = _resolve_source(params["path"], input_root)
    size = _require_file(source)
    limit = _bounded_limit(params.get("max_bytes"), "max_bytes", 1, MAX_TEXT_BYTES, DEFAULT_TEXT_BYTES)
    if size > limit:
        raise ValueError(f"File is {size} bytes; configured read limit is {limit}.")
    encoding = _text(params.get("encoding", "utf-8"), "encoding", 80)
    try:
        content = source.read_text(encoding=encoding)
    except (OSError, UnicodeError, LookupError) as exc:
        raise ValueError(f"Cannot decode text file: {exc}") from exc
    return {"path": str(source), "size_bytes": size, "encoding": encoding, "text": content}


def _copy_to_output(params: dict, input_root: Path, output_root: Path) -> dict:
    _require_keys(params, {"path", "output_path"}, {"path", "output_path"}, "parameters")
    source = _resolve_source(params["path"], input_root)
    size = _require_file(source)
    if size > MAX_FILE_BYTES:
        raise ValueError("Source file exceeds the 50 MiB task file limit.")
    relative = _safe_relative(params["output_path"])
    destination = _inside_output(output_root, relative)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() or destination.is_symlink():
        raise ValueError("Refusing to overwrite an existing output file.")
    with source.open("rb") as src, destination.open("xb") as dst:
        shutil.copyfileobj(src, dst, length=CHUNK_SIZE)
    return {"source": str(source), "output": relative.as_posix(), "size_bytes": size}


def _write_text(params: dict, output_root: Path) -> dict:
    _require_keys(params, {"output_path", "text", "encoding"}, {"output_path", "text"}, "parameters")
    if not isinstance(params["text"], str):
        raise ValueError("text must be a string.")
    encoding = _text(params.get("encoding", "utf-8"), "encoding", 80)
    try:
        data = params["text"].encode(encoding)
    except (LookupError, UnicodeError) as exc:
        raise ValueError(f"Cannot encode text: {exc}") from exc
    if len(data) > MAX_TEXT_BYTES:
        raise ValueError(f"Text output exceeds {MAX_TEXT_BYTES} bytes.")
    relative = _safe_relative(params["output_path"])
    destination = _inside_output(output_root, relative)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() or destination.is_symlink():
        raise ValueError("Refusing to overwrite an existing output file.")
    with destination.open("xb") as stream:
        stream.write(data)
    return {"output": relative.as_posix(), "size_bytes": len(data)}


def _archive_entries(archive: zipfile.ZipFile) -> tuple[list[zipfile.ZipInfo], int]:
    infos = archive.infolist()
    if len(infos) > MAX_ARCHIVE_FILES:
        raise ValueError(f"ZIP contains more than {MAX_ARCHIVE_FILES} entries.")
    total = 0
    safe_infos: list[zipfile.ZipInfo] = []
    seen: set[str] = set()
    for info in infos:
        if info.is_dir():
            continue
        relative = _safe_relative(info.filename, "ZIP member")
        folded = relative.as_posix().casefold()
        if folded in seen:
            raise ValueError(f"ZIP contains duplicate file paths: {info.filename}")
        seen.add(folded)
        mode = (info.external_attr >> 16) & 0xFFFF
        if stat.S_ISLNK(mode):
            raise ValueError(f"ZIP contains a symbolic link: {info.filename}")
        if info.file_size > MAX_FILE_BYTES:
            raise ValueError(f"ZIP member exceeds 50 MiB: {info.filename}")
        total += int(info.file_size)
        if total > MAX_TOTAL_BYTES:
            raise ValueError("ZIP expanded contents exceed the 100 MiB task limit.")
        safe_infos.append(info)
    return safe_infos, total


def _inspect_archive(params: dict, input_root: Path) -> dict:
    _require_keys(params, {"path", "verify"}, {"path"}, "parameters")
    source = _resolve_source(params["path"], input_root)
    size = _require_file(source)
    if size > MAX_FILE_BYTES:
        raise ValueError("ZIP file exceeds the 50 MiB task file limit.")
    verify = params.get("verify", True)
    if type(verify) is not bool:
        raise ValueError("verify must be a boolean.")
    try:
        with zipfile.ZipFile(source, "r") as archive:
            infos, total = _archive_entries(archive)
            bad_member = archive.testzip() if verify else None
            if bad_member:
                raise ValueError(f"ZIP CRC check failed for: {bad_member}")
            return {"path": str(source), "archive_size_bytes": size, "file_count": len(infos),
                    "expanded_size_bytes": total, "crc_verified": verify,
                    "entries": [{"path": info.filename, "size_bytes": int(info.file_size),
                                 "compressed_size_bytes": int(info.compress_size)} for info in infos]}
    except zipfile.BadZipFile as exc:
        raise ValueError(f"Invalid ZIP archive: {exc}") from exc


def _extract_archive(params: dict, input_root: Path, output_root: Path) -> dict:
    _require_keys(params, {"path", "extract_to", "verify"}, {"path"}, "parameters")
    source = _resolve_source(params["path"], input_root)
    size = _require_file(source)
    if size > MAX_FILE_BYTES:
        raise ValueError("ZIP file exceeds the 50 MiB task file limit.")
    extract_to = _safe_relative(params.get("extract_to", "extracted"), "extract_to")
    verify = params.get("verify", True)
    if type(verify) is not bool:
        raise ValueError("verify must be a boolean.")
    root = _inside_output(output_root, extract_to)
    try:
        with zipfile.ZipFile(source, "r") as archive:
            infos, total = _archive_entries(archive)
            if verify:
                bad_member = archive.testzip()
                if bad_member:
                    raise ValueError(f"ZIP CRC check failed for: {bad_member}")
            if root.exists():
                if not root.is_dir() or any(root.iterdir()):
                    raise ValueError("Extraction destination is not empty; refusing to overwrite files.")
            else:
                root.mkdir(parents=True, exist_ok=False)
            extracted = []
            for info in infos:
                relative = _safe_relative(info.filename, "ZIP member")
                destination = _inside_output(output_root, extract_to / relative)
                destination.parent.mkdir(parents=True, exist_ok=True)
                if destination.exists() or destination.is_symlink():
                    raise ValueError(f"Refusing to overwrite extracted file: {info.filename}")
                written = 0
                with archive.open(info, "r") as src, destination.open("xb") as dst:
                    while True:
                        chunk = src.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > MAX_FILE_BYTES:
                            raise ValueError(f"ZIP member exceeded limit while extracting: {info.filename}")
                        dst.write(chunk)
                if written != int(info.file_size):
                    raise ValueError(f"ZIP member size mismatch: {info.filename}")
                extracted.append({"path": (extract_to / relative).as_posix(), "size_bytes": written})
            return {"source": str(source), "output_directory": extract_to.as_posix(),
                    "file_count": len(extracted), "expanded_size_bytes": total,
                    "crc_verified": verify, "files": extracted}
    except zipfile.BadZipFile as exc:
        raise ValueError(f"Invalid ZIP archive: {exc}") from exc


def _create_archive(params: dict, input_root: Path, output_root: Path) -> dict:
    _require_keys(params, {"path", "output_path"}, {"path", "output_path"}, "parameters")
    source = _resolve_source(params["path"], input_root)
    if not source.is_dir():
        raise ValueError("archive.create path must be a directory.")
    relative = _safe_relative(params["output_path"])
    destination = _inside_output(output_root, relative)
    if destination.exists() or destination.is_symlink():
        raise ValueError("Refusing to overwrite an existing ZIP file.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    source_resolved = source.resolve()
    candidates: list[tuple[Path, str]] = []
    total = 0
    for current, dirs, filenames in os.walk(source_resolved, followlinks=False):
        base = Path(current)
        dirs[:] = [name for name in dirs if not _is_link(base / name)]
        for name in sorted(filenames, key=str.casefold):
            item = base / name
            if _is_link(item) or item.resolve(strict=True) == destination:
                continue
            size = _require_file(item)
            if size > MAX_FILE_BYTES:
                raise ValueError(f"Source file exceeds 50 MiB: {item.name}")
            total += size
            if total > MAX_TOTAL_BYTES:
                raise ValueError("Archive source exceeds 100 MiB total.")
            candidates.append((item, item.relative_to(source_resolved).as_posix()))
            if len(candidates) > MAX_ARCHIVE_FILES:
                raise ValueError(f"Directory contains more than {MAX_ARCHIVE_FILES} files.")
    temporary = destination.with_name(destination.name + f".{uuid.uuid4().hex}.tmp")
    try:
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for item, archive_name in candidates:
                archive.write(item, archive_name)
        archive_size = temporary.stat().st_size
        if archive_size > MAX_FILE_BYTES:
            raise ValueError("Created ZIP exceeds the 50 MiB output file limit.")
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    digest = hashlib.sha256()
    with destination.open("rb") as stream:
        for chunk in iter(lambda: stream.read(CHUNK_SIZE), b""):
            digest.update(chunk)
    return {"source": str(source), "output": relative.as_posix(), "file_count": len(candidates),
            "expanded_size_bytes": total, "archive_size_bytes": archive_size,
            "sha256": digest.hexdigest()}


def _dispatch_one(task: object, input_root: Path, output_root: Path) -> dict[str, Any]:
    task = _require_object(task, "task")
    _require_keys(task, {"id", "name", "parameters"}, {"name"}, "task")
    name = _text(task["name"], "task.name", 100)
    params = _require_object(task.get("parameters", {}), "task.parameters")
    if name not in _TASKS:
        raise ValueError(f"Unknown task '{name}'. Supported tasks: {', '.join(sorted(_TASKS))}")
    handlers = {
        "system.capabilities": lambda: {
            "tasks": [{"name": key, "description": value} for key, value in sorted(_TASKS.items())],
            "limits": {"tasks_per_job": MAX_TASKS, "text_read_bytes": MAX_TEXT_BYTES,
                       "archive_files": MAX_ARCHIVE_FILES, "file_bytes": MAX_FILE_BYTES,
                       "total_output_bytes": MAX_TOTAL_BYTES, "list_entries": MAX_LIST_ENTRIES},
        },
        "filesystem.list": lambda: _list_directory(params, input_root),
        "filesystem.find": lambda: _find(params, input_root),
        "filesystem.stat": lambda: _stat(params, input_root),
        "filesystem.hash": lambda: _hash(params, input_root),
        "filesystem.read_text": lambda: _read_text(params, input_root),
        "filesystem.copy_to_output": lambda: _copy_to_output(params, input_root, output_root),
        "filesystem.write_text": lambda: _write_text(params, output_root),
        "archive.inspect": lambda: _inspect_archive(params, input_root),
        "archive.extract": lambda: _extract_archive(params, input_root, output_root),
        "archive.create": lambda: _create_archive(params, input_root, output_root),
    }
    result = handlers[name]()
    return {"status": "completed", "id": task.get("id"), "task": name, "result": result}


def dispatch_many(spec: object, *, input_root: Path, output_root: Path) -> dict[str, Any]:
    """Validate and execute one task or a small ordered list; stop at first failure."""
    spec = _require_object(spec, "task specification")
    _require_keys(spec, {"task", "tasks"}, set(), "task specification")
    if ("task" in spec) == ("tasks" in spec):
        raise ValueError("Specify exactly one of 'task' or 'tasks'.")
    tasks = [spec["task"]] if "task" in spec else spec["tasks"]
    if not isinstance(tasks, list) or not tasks or len(tasks) > MAX_TASKS:
        raise ValueError(f"tasks must contain between 1 and {MAX_TASKS} operations.")
    input_root = Path(input_root).resolve()
    output_root = Path(output_root).resolve()
    results: list[dict[str, Any]] = []
    for index, task in enumerate(tasks):
        try:
            _reject_secrets(task, f"task[{index}]")
            results.append(_dispatch_one(task, input_root, output_root))
        except Exception as exc:
            return {"status": "failed", "completed_tasks": len(results),
                    "failed_index": index,
                    "failed_task": task.get("name") if isinstance(task, dict) else None,
                    "error": f"{type(exc).__name__}: {exc}", "results": results}
    return {"status": "completed", "completed_tasks": len(results), "results": results}
