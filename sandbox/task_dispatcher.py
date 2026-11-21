"""Declarative, allow-listed task dispatcher for Cloud Agent JSON jobs.

JSON selects a registered operation and supplies validated data. It never supplies
Python source, import names, shell commands, or callable expressions.
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

MAX_TEXT_BYTES = 256 * 1024
DEFAULT_TEXT_BYTES = 64 * 1024
MAX_ARCHIVE_FILES = 250
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_TOTAL_BYTES = 100 * 1024 * 1024
MAX_LIST_ENTRIES = 1000
CHUNK_SIZE = 1024 * 1024

_TASKS = {
    "system.capabilities": "Return the task names and runtime limits.",
    "filesystem.list": "List one directory without following links or junctions.",
    "filesystem.stat": "Read metadata for one file or directory.",
    "filesystem.read_text": "Read a bounded UTF-8 or explicitly encoded text file.",
    "filesystem.copy_to_output": "Copy one file into the task output folder; the source is not changed.",
    "filesystem.write_text": "Create a text file inside the task output folder.",
    "archive.inspect": "List ZIP contents and optionally verify CRC data.",
    "archive.extract": "Safely extract a bounded ZIP into the task output folder.",
}


def _is_link(path: Path) -> bool:
    try:
        return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())
    except OSError:
        return True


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


def _resolve_source(raw: object, input_root: Path) -> Path:
    value = _text(raw, "path")
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        parts = PurePosixPath(value.replace("\\", "/")).parts
        if not parts or any(part in {"", ".", ".."} for part in parts):
            raise ValueError("Relative source paths cannot contain '.', '..' or empty components.")
        candidate = input_root.joinpath(*parts)
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"Source path is unavailable: {value}") from exc
    # Do not silently read through a final symlink or Windows junction.
    if _is_link(candidate):
        raise ValueError("Source symlinks and junctions are not supported.")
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


def _list_directory(params: dict, input_root: Path) -> dict:
    _require_keys(params, {"path", "recursive", "max_entries"}, {"path"}, "parameters")
    source = _resolve_source(params["path"], input_root)
    if not source.is_dir() or _is_link(source):
        raise ValueError("filesystem.list path must be a directory.")
    recursive = params.get("recursive", False)
    if type(recursive) is not bool:
        raise ValueError("recursive must be a boolean.")
    try:
        limit = int(params.get("max_entries", MAX_LIST_ENTRIES))
    except (TypeError, ValueError):
        raise ValueError("max_entries must be an integer.") from None
    if not 1 <= limit <= MAX_LIST_ENTRIES:
        raise ValueError(f"max_entries must be between 1 and {MAX_LIST_ENTRIES}.")
    entries: list[dict] = []
    skipped_links = 0

    def add_item(item: Path, relative: str) -> None:
        nonlocal skipped_links
        if _is_link(item):
            skipped_links += 1
            return
        try:
            info = item.stat(follow_symlinks=False)
        except OSError:
            return
        entries.append({
            "path": relative.replace("\\", "/"),
            "type": "directory" if stat.S_ISDIR(info.st_mode) else "file" if stat.S_ISREG(info.st_mode) else "other",
            "size_bytes": int(info.st_size) if stat.S_ISREG(info.st_mode) else None,
        })

    if recursive:
        for current, dirs, files in os.walk(source, followlinks=False):
            base = Path(current)
            safe_dirs = []
            for name in sorted(dirs, key=str.casefold):
                item = base / name
                if _is_link(item):
                    skipped_links += 1
                else:
                    safe_dirs.append(name)
                    add_item(item, item.relative_to(source).as_posix())
            dirs[:] = safe_dirs
            for name in sorted(files, key=str.casefold):
                add_item(base / name, (base / name).relative_to(source).as_posix())
                if len(entries) >= limit:
                    break
            if len(entries) >= limit:
                break
    else:
        for item in sorted(source.iterdir(), key=lambda p: p.name.casefold()):
            add_item(item, item.name)
            if len(entries) >= limit:
                break
    return {"path": str(source), "entries": entries, "count": len(entries),
            "truncated": len(entries) >= limit, "links_skipped": skipped_links}


def _stat(params: dict, input_root: Path) -> dict:
    _require_keys(params, {"path"}, {"path"}, "parameters")
    source = _resolve_source(params["path"], input_root)
    if _is_link(source):
        raise ValueError("Symlinks and junctions are not supported.")
    info = source.stat()
    return {
        "path": str(source),
        "type": "directory" if source.is_dir() else "file" if source.is_file() else "other",
        "size_bytes": int(info.st_size),
        "modified_time_ns": int(info.st_mtime_ns),
    }


def _read_text(params: dict, input_root: Path) -> dict:
    _require_keys(params, {"path", "encoding", "max_bytes"}, {"path"}, "parameters")
    source = _resolve_source(params["path"], input_root)
    size = _require_file(source)
    try:
        limit = int(params.get("max_bytes", DEFAULT_TEXT_BYTES))
    except (TypeError, ValueError):
        raise ValueError("max_bytes must be an integer.") from None
    if not 1 <= limit <= MAX_TEXT_BYTES:
        raise ValueError(f"max_bytes must be between 1 and {MAX_TEXT_BYTES}.")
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
    data = params["text"].encode(_text(params.get("encoding", "utf-8"), "encoding", 80))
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
    safe_infos = []
    for info in infos:
        if info.is_dir():
            continue
        relative = _safe_relative(info.filename, "ZIP member")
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
            return {
                "path": str(source), "archive_size_bytes": size, "file_count": len(infos),
                "expanded_size_bytes": total, "crc_verified": verify,
                "entries": [{"path": info.filename, "size_bytes": int(info.file_size),
                             "compressed_size_bytes": int(info.compress_size)} for info in infos],
            }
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
            if root.exists() and any(root.iterdir()):
                raise ValueError("Extraction destination is not empty; refusing to overwrite files.")
            root.mkdir(parents=True, exist_ok=True)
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


def dispatch(spec: object, *, input_root: Path, output_root: Path) -> dict[str, Any]:
    """Validate a task specification and execute one registered built-in handler."""
    spec = _require_object(spec, "task")
    _require_keys(spec, {"name", "parameters"}, {"name"}, "task")
    name = _text(spec["name"], "task.name", 100)
    params = _require_object(spec.get("parameters", {}), "task.parameters")
    input_root = Path(input_root).resolve()
    output_root = Path(output_root).resolve()
    if name not in _TASKS:
        raise ValueError(f"Unknown task '{name}'. Supported tasks: {', '.join(sorted(_TASKS))}")

    handlers = {
        "system.capabilities": lambda: {
            "tasks": [{"name": key, "description": value} for key, value in sorted(_TASKS.items())],
            "limits": {"text_read_bytes": MAX_TEXT_BYTES, "archive_files": MAX_ARCHIVE_FILES,
                       "file_bytes": MAX_FILE_BYTES, "total_output_bytes": MAX_TOTAL_BYTES,
                       "list_entries": MAX_LIST_ENTRIES},
        },
        "filesystem.list": lambda: _list_directory(params, input_root),
        "filesystem.stat": lambda: _stat(params, input_root),
        "filesystem.read_text": lambda: _read_text(params, input_root),
        "filesystem.copy_to_output": lambda: _copy_to_output(params, input_root, output_root),
        "filesystem.write_text": lambda: _write_text(params, output_root),
        "archive.inspect": lambda: _inspect_archive(params, input_root),
        "archive.extract": lambda: _extract_archive(params, input_root, output_root),
    }
    result = handlers[name]()
    return {"status": "completed", "task": name, "result": result}
