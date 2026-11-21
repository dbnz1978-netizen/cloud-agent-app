from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path, PurePosixPath

# Cloud Agent v1.6.5 release integrity checks.


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_installed_integrity(root: Path) -> dict:
    """Verify the file hashes recorded by the last successful Cloud Agent update."""
    root = Path(root).resolve()
    receipt_path = root / "updates" / "installed_version.json"
    if not receipt_path.is_file():
        return {"status": "not_available", "version": "", "checked_files": 0, "problems": []}
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        return {"status": "mismatch", "version": "", "checked_files": 0,
                "problems": [f"Не удалось прочитать installed_version.json: {exc}"]}

    version = str(receipt.get("version") or "") if isinstance(receipt, dict) else ""
    files = receipt.get("files") if isinstance(receipt, dict) else None
    if not isinstance(files, list) or not files:
        return {"status": "legacy_unverified", "version": version, "checked_files": 0, "problems": []}

    problems = []
    checked = 0
    for entry in files:
        if not isinstance(entry, dict):
            problems.append("Некорректная запись в манифесте целостности.")
            continue
        relative = entry.get("path")
        expected_size = entry.get("size_bytes")
        expected_hash = str(entry.get("sha256") or "").lower()
        if (not isinstance(relative, str) or not relative or type(expected_size) is not int
            or expected_size < 0 or not re.fullmatch(r"[0-9a-f]{64}", expected_hash)):
            problems.append(f"Некорректные контрольные данные: {relative!r}.")
            continue
        normalized = relative.replace("\\", "/")
        posix = PurePosixPath(normalized)
        if posix.is_absolute() or any(part in {"", ".", ".."} for part in posix.parts) or ":" in normalized:
            problems.append(f"Недопустимый путь в манифесте: {relative}.")
            continue
        candidate = root.joinpath(*posix.parts)
        current = root
        if any((current := current / part).is_symlink() for part in posix.parts):
            problems.append(f"Компонент заменён символической ссылкой: {relative}.")
            continue
        try:
            if not candidate.is_file():
                problems.append(f"Файл отсутствует: {relative}.")
                continue
            actual_size = candidate.stat().st_size
            actual_hash = _sha256_file(candidate)
            valid = True
            if actual_size != expected_size:
                problems.append(f"Размер не совпадает: {relative} (ожидалось {expected_size}, получено {actual_size}).")
                valid = False
            if actual_hash != expected_hash:
                problems.append(f"SHA-256 не совпадает: {relative}.")
                valid = False
            if not valid:
                continue
            checked += 1
        except OSError as exc:
            problems.append(f"Не удалось проверить {relative}: {exc}.")

    return {"status":"ok" if not problems and checked == len(files) else "mismatch",
            "version":version,"checked_files":checked,"total_files":len(files),"problems":problems}
