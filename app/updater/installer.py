from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Callable

from app.updater.integrity import verify_installed_integrity


class InstallerError(RuntimeError):
    pass


_PROTECTED_NAMES = {
    "config.json",
    "sbx_config.json",
    "cloud_agent_stats.json",
    "cloud_agent.log",
    "cloud_agent_control.json",
    "cloud_agent.lock",
    "cloud_agent_crash.log",
    ".deepseekchat_service_token",
}
_PROTECTED_PREFIXES = (
    "sandbox/python/",
    "sandbox/libs/",
    "sandbox/browser/",
    "sandbox/node/",
    "sandbox/git/",
    "sandbox/npm-cache/",
    "sandbox/npm-global/",
    "sandbox/git-home/",
    "sandbox/.deepseekchat_service/",
    "bootstrap/sync_backups/",
    "jobs/",
    "updates/",
    "instructions_cache/",
    "data/",
    "files/",
    "backups/",
    "cache/",
    ".cloudagent/",
)
_MAX_FILES = 10000
_MAX_TOTAL_UNCOMPRESSED = 2 * 1024 * 1024 * 1024
_MAX_SINGLE_FILE = 512 * 1024 * 1024

_REQUIRED_EXE_UPDATE_FILES = {
    "cloudagent.exe",
    "version",
    "_internal/app/sandbox/shared_service.py",
    "_internal/sandbox/handler.py",
    "_internal/sandbox/shared_client.py",
    "_internal/sandbox/sbx.py",
    "_internal/sandbox/sbx_ipc.py",
    "_internal/sandbox/appcontainer_runner.py",
    "_internal/sandbox/appcontainer_broker.py",
    "_internal/sandbox/network_gateway.py",
}
_REQUIRED_PYTHON_UPDATE_FILES = {
    "version",
    "app/main.py",
    "app/sandbox/controller.py",
    "app/sandbox/shared_service.py",
    "requirements-runtime.txt",
}


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _wait_for_parent(pid: int, timeout_seconds: int = 120) -> None:
    if pid <= 0 or pid == os.getpid():
        raise InstallerError("Некорректный PID обновляемого приложения.")
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            error = ctypes.get_last_error()
            if error in (6, 87):
                return  # Process already exited.
            raise InstallerError(f"Не удалось дождаться закрытия Cloud Agent (WinError {error}).")
        try:
            result = kernel32.WaitForSingleObject(handle, timeout_seconds * 1000)
            if result != 0:
                raise InstallerError("Cloud Agent не завершился за отведённое время. Файлы не изменены.")
        finally:
            kernel32.CloseHandle(handle)
    else:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.2)
        raise InstallerError("Cloud Agent не завершился за отведённое время. Файлы не изменены.")


def _normalize_archive_path(name: str, strip_prefix: str) -> str | None:
    if not name or "\\" in name or name.startswith("/"):
        raise InstallerError(f"Небезопасный путь в ZIP: {name!r}")
    windows_path = PureWindowsPath(name)
    if windows_path.is_absolute() or windows_path.drive or ":" in name:
        raise InstallerError(f"Абсолютный или drive-qualified путь в ZIP запрещён: {name!r}")
    pure = PurePosixPath(name)
    if pure.is_absolute() or ".." in pure.parts:
        raise InstallerError(f"Небезопасный путь в ZIP: {name!r}")
    for component in pure.parts:
        if component.endswith((".", " ")):
            raise InstallerError(f"Недопустимое имя Windows-файла в ZIP: {name!r}")
        device = component.split(".", 1)[0].upper()
        if device in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}:
            raise InstallerError(f"Зарезервированное имя Windows-файла в ZIP: {name!r}")

    normalized = pure.as_posix().rstrip("/")
    if not normalized:
        return None
    if strip_prefix and normalized.startswith(strip_prefix):
        normalized = normalized[len(strip_prefix):]
    if not normalized:
        return None
    lower = normalized.lower()
    # Preserve every user-managed bootstrap/package asset except the official
    # instruction bundle, which is an explicit part of application releases.
    if lower.startswith("bootstrap/package/") and not lower.startswith(
        "bootstrap/package/chatgpt_instructions/"
    ):
        return None
    if any(lower.startswith(prefix.lower()) for prefix in _PROTECTED_PREFIXES):
        return None
    base = PurePosixPath(normalized).name.lower()
    if base in _PROTECTED_NAMES or base.startswith((".env.", "cloud_agent.log", "cloud_agent_crash.log")):
        return None
    if PurePosixPath(normalized).suffix.lower() in {".pfx", ".p12", ".token", ".key"}:
        raise InstallerError(f"Пакет содержит запрещённый секретный файл: {normalized}")
    if "__pycache__" in PurePosixPath(normalized).parts or lower.endswith((".pyc", ".pyo")):
        return None
    return normalized


def _stage_archive(archive_path: Path, stage_root: Path) -> list[tuple[str, Path]]:
    """Validate a ZIP and stream its files to a staging directory.

    No archive bytes are kept in memory: compressed or malicious assets cannot
    exhaust RAM simply because the signed manifest advertises a large package.
    """
    try:
        with zipfile.ZipFile(archive_path) as archive:
            infos = [info for info in archive.infolist() if not info.is_dir()]
            if len(infos) > _MAX_FILES:
                raise InstallerError("В пакете слишком много файлов.")
            first_parts = {
                PurePosixPath(info.filename).parts[0]
                for info in infos if PurePosixPath(info.filename).parts
            }
            strip_prefix = "CloudAgent_Portable/" if first_parts == {"CloudAgent_Portable"} else ""
            total = 0
            staged: list[tuple[str, Path]] = []
            seen: set[str] = set()
            for info in infos:
                mode = (info.external_attr >> 16) & 0xFFFF
                if stat.S_ISLNK(mode):
                    raise InstallerError(f"Символическая ссылка в ZIP запрещена: {info.filename}")
                if info.file_size > _MAX_SINGLE_FILE:
                    raise InstallerError(f"Слишком большой файл в ZIP: {info.filename}")
                total += info.file_size
                if total > _MAX_TOTAL_UNCOMPRESSED:
                    raise InstallerError("Распакованный пакет превышает 2 ГБ.")
                relative = _normalize_archive_path(info.filename, strip_prefix)
                if relative is None:
                    continue
                key = relative.casefold()
                if key in seen:
                    raise InstallerError(f"Повторяющийся путь в ZIP: {relative}")
                seen.add(key)

                target = stage_root.joinpath(*PurePosixPath(relative).parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                written = 0
                with archive.open(info, "r") as source, target.open("wb") as destination:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > info.file_size or written > _MAX_SINGLE_FILE:
                            raise InstallerError(f"Размер файла в ZIP превышает объявленный: {relative}")
                        destination.write(chunk)
                if written != info.file_size:
                    raise InstallerError(f"Размер файла в ZIP не совпадает: {relative}")
                staged.append((relative, target))
            if not staged:
                raise InstallerError("В ZIP не найдено ни одного допустимого файла приложения.")
            return staged
    except zipfile.BadZipFile as exc:
        raise InstallerError("Архив обновления повреждён.") from exc


def _validate_staged_package(
    staged_files: list[tuple[str, Path]],
    expected_version: str,
    restart_mode: str,
) -> None:
    """Reject incomplete or mismatched packages before touching the installed app."""
    files = {relative.casefold(): path for relative, path in staged_files}
    if restart_mode == "exe":
        required = _REQUIRED_EXE_UPDATE_FILES
    elif restart_mode == "python":
        required = _REQUIRED_PYTHON_UPDATE_FILES
    else:
        raise InstallerError("Неизвестный способ запуска Cloud Agent; обновление отменено.")

    missing = sorted(
        relative for relative in required
        if relative not in files or not files[relative].is_file() or files[relative].stat().st_size <= 0
    )
    if missing:
        raise InstallerError(
            "Пакет обновления неполный: отсутствуют обязательные компоненты: "
            + ", ".join(missing)
            + ". Файлы установленной версии не изменены."
        )

    version_path = files["version"]
    try:
        packaged_version = version_path.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError) as exc:
        raise InstallerError(f"Не удалось прочитать VERSION из пакета обновления: {exc}") from exc
    if packaged_version != str(expected_version):
        raise InstallerError(
            "Версия внутри ZIP не совпадает с версией манифеста "
            f"(ZIP: {packaged_version or 'пусто'}, манифест: {expected_version}). "
            "Обновление отменено; установленная версия не изменена."
        )


def _restart(root: Path, mode: str, python_executable: str | None) -> subprocess.Popen:
    flags = 0
    environment = os.environ.copy()
    if os.name == "nt":
        flags = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
    if mode == "exe":
        executable = root / "CloudAgent.exe"
        if not executable.is_file():
            raise InstallerError("После обновления отсутствует CloudAgent.exe.")
        return subprocess.Popen([str(executable)], cwd=str(root), creationflags=flags)

    if mode == "python":
        executable = str(python_executable or "").strip()
        if not executable or not Path(executable).is_file():
            raise InstallerError("Не найден Python, используемый исходной версией Cloud Agent.")
        environment["PYTHONPATH"] = str(root)
        environment["PYTHONUNBUFFERED"] = "1"
        environment["PYTHONFAULTHANDLER"] = "1"
        environment["CLOUD_AGENT_CONSOLE"] = "0"
        return subprocess.Popen(
            [executable, "-X", "faulthandler", "-u", "-m", "app.main"],
            cwd=str(root), env=environment, creationflags=flags,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    raise InstallerError("Неизвестный способ запуска Cloud Agent.")


def _install_python_runtime_requirements(root: Path, python_executable: str | None) -> None:
    executable = str(python_executable or "").strip()
    if not executable or not Path(executable).is_file():
        raise InstallerError("Не найден Python для обновления зависимостей Python-версии.")
    requirements = root / "requirements-runtime.txt"
    if not requirements.is_file():
        raise InstallerError("В исходном пакете отсутствует requirements-runtime.txt.")
    try:
        result = subprocess.run(
            [
                executable, "-m", "pip", "install",
                "--disable-pip-version-check", "-r", str(requirements),
            ],
            cwd=str(root), capture_output=True, text=True, timeout=900, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InstallerError(f"Не удалось обновить зависимости Python: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise InstallerError(
            "Не удалось установить новые зависимости Python. "
            "Обновление приложения будет отменено. "
            + detail[-1500:]
        )

def _safe_destination(root: Path, relative: str) -> Path:
    """Create parent folders without following links outside the install root."""
    root_real = Path(root).resolve()
    current = root_real
    parts = PurePosixPath(relative).parts
    for component in parts[:-1]:
        current = current / component
        if current.is_symlink():
            raise InstallerError(f"Символическая ссылка внутри папки приложения запрещена: {relative}")
        if current.exists() and not current.is_dir():
            raise InstallerError(f"Ожидался каталог, но найден файл: {current}")
        current.mkdir(exist_ok=True)
        resolved = current.resolve()
        try:
            resolved.relative_to(root_real)
        except ValueError as exc:
            raise InstallerError(f"Путь обновления выходит за пределы папки Cloud Agent: {relative}") from exc
        current = resolved

    destination = current / parts[-1]
    if destination.is_symlink():
        raise InstallerError(f"Нельзя заменять символическую ссылку в папке приложения: {relative}")
    try:
        destination.parent.resolve().relative_to(root_real)
    except ValueError as exc:
        raise InstallerError(f"Путь обновления выходит за пределы папки Cloud Agent: {relative}") from exc
    return destination


def _restore_installed_files(installed: list[tuple[Path, Path | None]]) -> None:
    for destination, previous in reversed(installed):
        try:
            if previous is not None and previous.exists():
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(previous, destination)
            else:
                destination.unlink(missing_ok=True)
        except OSError:
            pass


def _restore_install_receipt(
    receipt_path: Path,
    receipt_existed: bool,
    receipt_backup: Path | None,
) -> None:
    try:
        if receipt_existed and receipt_backup is not None and receipt_backup.is_file():
            shutil.copy2(receipt_backup, receipt_path)
        elif not receipt_existed:
            receipt_path.unlink(missing_ok=True)
    except OSError:
        pass


def _restart_previous_version(
    target_root: Path,
    restart_mode: str,
    python_executable: str | None,
) -> str:
    try:
        process = _restart(target_root, restart_mode, python_executable)
        time.sleep(4.0)
        if process.poll() is not None:
            raise InstallerError("Предыдущая версия тоже завершилась сразу после запуска.")
        return "Предыдущая версия восстановлена и запущена."
    except Exception as exc:
        return f"Файлы предыдущей версии восстановлены, но автоматический запуск не удался: {exc}"


def apply_update(
    archive_path: Path,
    target_root: Path,
    expected_sha256: str,
    version: str,
    parent_pid: int,
    restart_mode: str,
    python_executable: str | None = None,
    on_status: Callable[[str], None] | None = None,
    restart: bool = True,
) -> Path:
    status = on_status or (lambda _message: None)
    archive_path = Path(archive_path).resolve()
    target_root = Path(target_root).resolve()
    if not target_root.is_dir():
        raise InstallerError("Не найдена папка установленного Cloud Agent.")

    # The helper must not touch app files while the main process is alive.
    status("Ожидаю полного завершения Cloud Agent…")
    _wait_for_parent(int(parent_pid))

    updates_root = target_root / "updates"
    stage_root: Path | None = None
    installed: list[tuple[Path, Path | None]] = []
    receipt_path = updates_root / "installed_version.json"
    receipt_existed = False
    receipt_backup: Path | None = None
    receipt_touched = False
    backup_root = updates_root / "backups" / (
        f"{version}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}"
    )
    digest = ""

    status("Проверяю архив и готовлю резервную копию…")
    try:
        if not archive_path.is_file():
            raise InstallerError("Не найден загруженный пакет обновления.")
        digest = sha256_file(archive_path)
        if digest.lower() != str(expected_sha256).lower():
            raise InstallerError("SHA-256 пакета изменился после проверки. Обновление отменено.")

        if updates_root.is_symlink():
            raise InstallerError("Папка updates не может быть символической ссылкой.")
        updates_root.mkdir(parents=True, exist_ok=True)
        try:
            updates_root.resolve().relative_to(target_root)
        except ValueError as exc:
            raise InstallerError("Папка updates выходит за пределы Cloud Agent.") from exc

        backups_root = updates_root / "backups"
        if backups_root.is_symlink():
            raise InstallerError("Папка backups не может быть символической ссылкой.")
        backups_root.mkdir(parents=True, exist_ok=True)
        try:
            backups_root.resolve().relative_to(target_root)
        except ValueError as exc:
            raise InstallerError("Папка резервных копий выходит за пределы Cloud Agent.") from exc

        stage_root = Path(tempfile.mkdtemp(prefix=".staging-", dir=updates_root))

        if receipt_path.is_symlink() or (receipt_path.exists() and not receipt_path.is_file()):
            raise InstallerError("Путь installed_version.json занят недопустимым объектом.")
        receipt_existed = receipt_path.is_file()

        staged_files = _stage_archive(archive_path, stage_root)
        _validate_staged_package(staged_files, version, restart_mode)
        backup_manifest: list[dict[str, object]] = []
        installed_integrity_files: list[dict[str, object]] = []

        for relative, staged in staged_files:
            destination = _safe_destination(target_root, relative)
            previous: Path | None = None
            staged_size = staged.stat().st_size
            staged_hash = sha256_file(staged)
            manifest_entry: dict[str, object] = {
                "path": relative, "installed_size_bytes": staged_size,
                "installed_sha256": staged_hash, "previous": False,
            }
            if destination.exists():
                if destination.is_dir():
                    raise InstallerError(f"Пакет пытается заменить каталог файлом: {relative}")
                previous = backup_root.joinpath(*PurePosixPath(relative).parts)
                previous.parent.mkdir(parents=True, exist_ok=True)
                previous_size = destination.stat().st_size
                previous_hash = sha256_file(destination)
                shutil.copy2(destination, previous)
                if previous.stat().st_size != previous_size or sha256_file(previous) != previous_hash:
                    raise InstallerError(f"Резервная копия не прошла проверку SHA-256: {relative}. Исходный файл не заменён.")
                manifest_entry.update({"previous":True,"previous_size_bytes":previous_size,"previous_sha256":previous_hash})

            os.replace(staged, destination)
            installed.append((destination, previous))
            if destination.stat().st_size != staged_size or sha256_file(destination) != staged_hash:
                raise InstallerError(f"Установленный файл не прошёл проверку целостности: {relative}.")
            installed_integrity_files.append({"path":relative,"size_bytes":staged_size,"sha256":staged_hash})
            backup_manifest.append(manifest_entry)

        backup_root.mkdir(parents=True, exist_ok=True)
        (backup_root / "backup_manifest.json").write_text(
            json.dumps({"version": version, "files": backup_manifest}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        if receipt_existed:
            receipt_backup = backup_root / "_previous_installed_version.json"
            shutil.copy2(receipt_path, receipt_backup)

        receipt_tmp = updates_root / (
            f".installed_version-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%f')}.tmp"
        )
        receipt_tmp.write_text(json.dumps({
            "version": version,
            "installed_at": datetime.now(timezone.utc).isoformat(),
            "archive_sha256": digest,
            "backup": str(backup_root),
            "integrity_schema": "cloud-agent-installed-files/v1",
            "files": installed_integrity_files,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        receipt_touched = True
        os.replace(receipt_tmp, receipt_path)
        integrity_result = verify_installed_integrity(target_root)
        if integrity_result.get("status") != "ok":
            details = "; ".join(integrity_result.get("problems") or [])
            raise InstallerError("Новая установка не прошла итоговую проверку целостности. " + details)

    except Exception as exc:
        _restore_installed_files(installed)
        if receipt_touched:
            _restore_install_receipt(receipt_path, receipt_existed, receipt_backup)
        if stage_root is not None:
            shutil.rmtree(stage_root, ignore_errors=True)
        status("Обновление отменено. Возвращаю прежнюю версию…")
        restart_note = (
            _restart_previous_version(target_root, restart_mode, python_executable)
            if restart else "Перезапуск отключён тестовым режимом."
        )
        raise InstallerError(
            f"Не удалось установить обновление: {exc}. {restart_note}"
        ) from exc
    finally:
        if stage_root is not None:
            shutil.rmtree(stage_root, ignore_errors=True)

    if restart:
        try:
            if restart_mode == "python":
                status("Обновляю зависимости Python для новой версии…")
                _install_python_runtime_requirements(target_root, python_executable)

            status("Обновление установлено. Запускаю Cloud Agent…")
            process = _restart(target_root, restart_mode, python_executable)
            time.sleep(5.0)
            if process.poll() is not None:
                raise InstallerError("Обновлённый процесс Cloud Agent завершился сразу после запуска.")
        except Exception as exc:
            status("Новая версия не запустилась. Восстанавливаю предыдущие файлы…")
            _restore_installed_files(installed)
            if receipt_touched:
                _restore_install_receipt(receipt_path, receipt_existed, receipt_backup)
            restart_note = _restart_previous_version(target_root, restart_mode, python_executable)
            raise InstallerError(
                f"Новая версия не запустилась; файлы приложения восстановлены. {restart_note} Причина: {exc}"
            ) from exc

    return backup_root
