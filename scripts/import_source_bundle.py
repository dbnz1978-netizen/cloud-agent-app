from __future__ import annotations

import hashlib
import re
import stat
import sys
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "source-bundle" / "CloudAgent_App_Source_1.2.0.zip"
EXPECTED_SHA256 = "92ebc46839646f7e9bebedf9f285982383788b12169e0648ffbce6c7dbb2bd77"
MAX_FILES = 250
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_TOTAL_BYTES = 100 * 1024 * 1024

FORBIDDEN_NAMES = {
    "config.json",
    "sbx_config.json",
    ".env",
    "cloud_agent_stats.json",
    "cloud_agent_control.json",
    "cloud-agent.lock",
    ".deepseekchat_service_token",
}
FORBIDDEN_PREFIXES = (
    "sandbox/python/",
    "sandbox/libs/",
    "sandbox/browser/",
    "sandbox/.deepseekchat_service/",
)
CURRENT_INSTRUCTIONS_PREFIX = "bootstrap/package/CHATGPT_INSTRUCTIONS/"
TOKEN_RE = re.compile(rb"(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{20,}")
PRIVATE_KEY_RE = re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")


def fail(message: str) -> None:
    raise SystemExit(f"IMPORT REFUSED: {message}")


def safe_target(name: str) -> Path | None:
    if not name or "\\" in name or name.startswith("/"):
        fail(f"unsafe archive path: {name!r}")

    pure = PurePosixPath(name)
    if pure.is_absolute() or ".." in pure.parts:
        fail(f"unsafe archive path: {name!r}")
    if pure.parts and ":" in pure.parts[0]:
        fail(f"unsafe drive-qualified path: {name!r}")

    normalized = pure.as_posix()
    lower = normalized.lower()
    if any(lower.startswith(prefix.lower()) for prefix in FORBIDDEN_PREFIXES):
        fail(f"downloaded runtime is not allowed in source: {normalized}")

    base = pure.name.lower()
    if (
        base in FORBIDDEN_NAMES
        or base.startswith((".env.", "cloud_agent.log", "cloud_agent_crash.log"))
        or pure.suffix.lower() in {".pfx", ".p12", ".token", ".key"}
    ):
        fail(f"local credential or user-data file is not allowed: {normalized}")

    if normalized.endswith((".pyc", ".pyo")) or "__pycache__" in pure.parts:
        return None

    # Keep the release repository's CI, updater and security policies.
    if normalized == ".gitignore":
        return None
    if normalized == "README.md":
        return ROOT / "docs" / "APP_README_RU.md"
    if normalized == "IMPORT_TO_GITHUB_RU.md":
        return None
    if normalized.startswith(".github/workflows/"):
        return None

    # These are copied from the current chatgpt-cloud-agent repository
    # immediately before import; never overwrite them with bundled copies.
    if normalized.startswith(CURRENT_INSTRUCTIONS_PREFIX):
        return None

    return ROOT.joinpath(*pure.parts)


def main() -> int:
    if not ARCHIVE.is_file():
        fail("upload source-bundle/CloudAgent_App_Source_1.2.0.zip to the repository first")

    digest = hashlib.sha256(ARCHIVE.read_bytes()).hexdigest()
    if digest != EXPECTED_SHA256:
        fail(f"source archive SHA-256 mismatch: {digest}")

    prepared: list[tuple[Path, bytes]] = []
    seen: set[str] = set()
    total = 0

    with zipfile.ZipFile(ARCHIVE) as archive:
        infos = [info for info in archive.infolist() if not info.is_dir()]
        if len(infos) > MAX_FILES:
            fail(f"too many files in archive: {len(infos)}")

        for info in infos:
            mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(mode):
                fail(f"symbolic links are not allowed: {info.filename}")
            if info.file_size > MAX_FILE_BYTES:
                fail(f"file exceeds 50 MiB: {info.filename}")

            total += info.file_size
            if total > MAX_TOTAL_BYTES:
                fail("uncompressed archive exceeds 100 MiB")

            target = safe_target(info.filename)
            if target is None:
                continue

            relative = target.relative_to(ROOT).as_posix().lower()
            if relative in seen:
                fail(f"duplicate target path in archive: {relative}")
            seen.add(relative)

            data = archive.read(info)
            if TOKEN_RE.search(data) or PRIVATE_KEY_RE.search(data):
                fail(f"possible embedded credential/private key detected in {info.filename}")
            prepared.append((target, data))

    # Complete all validation before changing any tracked source files.
    for target, data in prepared:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    # os.kill(pid, 0) is not a safe process-existence probe on Windows:
    # the Windows implementation can call TerminateProcess. Use OpenProcess
    # and GetExitCodeProcess for the Job Object descendant assertion instead.
    lifecycle_test = ROOT / "tests" / "test_process_lifecycle.py"
    if lifecycle_test.is_file():
        lifecycle_text = lifecycle_test.read_text(encoding="utf-8")
        old_probe = '''        with pytest.raises(ProcessLookupError):
            os.kill(child_pid, 0)
'''
        new_probe = '''        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
            kernel32.GetExitCodeProcess.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
            kernel32.CloseHandle.restype = wintypes.BOOL

            handle = kernel32.OpenProcess(0x1000, False, child_pid)
            if handle:
                try:
                    exit_code = wintypes.DWORD()
                    assert kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                    assert exit_code.value != 259, "descendant process is still active"
                finally:
                    kernel32.CloseHandle(handle)
            else:
                assert ctypes.get_last_error() == 87, "could not verify descendant process state"
        else:
            with pytest.raises(ProcessLookupError):
                os.kill(child_pid, 0)
'''
        if old_probe not in lifecycle_text:
            fail("expected Windows process-lifecycle assertion was not found; refusing blind test edit")
        lifecycle_test.write_text(lifecycle_text.replace(old_probe, new_probe, 1), encoding="utf-8")

    # Local portable builds preserve settings/runtime, but CI release builds must be clean.
    build_script = ROOT / "build.bat"
    if build_script.is_file():
        build_text = build_script.read_text(encoding="utf-8-sig")
        start_marker = "rem Bootstrap a fresh portable folder with existing local settings and runtime, but never overwrite output-side user data."
        end_marker = '\nif not exist "%OUT_DIR%\\CloudAgent.exe"'
        if start_marker in build_text and end_marker in build_text:
            before, remainder = build_text.split(start_marker, 1)
            bootstrap_block, after = remainder.split(end_marker, 1)
            block_lines = bootstrap_block.strip("\r\n").splitlines()
            wrapped = (
                start_marker
                + "\nif not defined CI (\n"
                + "\n".join("    " + line for line in block_lines)
                + "\n)\n"
            )
            build_text = before + wrapped + end_marker + after
            build_script.write_text(build_text, encoding="utf-8")
        elif "if not defined CI (" not in build_text:
            fail("could not isolate portable user-data bootstrap block in build.bat")

    # Preserve the release-repository README and replace its import status.
    readme = ROOT / "README.md"
    original = readme.read_text(encoding="utf-8")
    start = "## Статус импорта"
    end = "## Важно: обновлятор ещё не включён"
    imported_section = """## Исходники

Исходный комплект версии 1.2.0 импортирован в репозиторий: app/, sandbox/, tests/, сборочные сценарии и документация. Актуальные инструкции синхронизированы из отдельного репозитория очереди заданий.

Windows CI и проверочная сборка EXE выполняются workflow импорта.

"""
    if start in original and end in original:
        before, rest = original.split(start, 1)
        _, after = rest.split(end, 1)
        readme.write_text(before + imported_section + end + after, encoding="utf-8")
    elif "## Исходники" not in original:
        readme.write_text(original.rstrip() + "\n\n" + imported_section, encoding="utf-8")

    # Keep the app's original ignore rules in the release documentation,
    # but preserve the already reviewed top-level .gitignore.
    app_ignore = ROOT / "docs" / "APP_GITIGNORE.txt"
    archive_ignore = next(
        (data for target, data in prepared if target == ROOT / ".gitignore"),
        None,
    )
    if archive_ignore is not None:
        app_ignore.parent.mkdir(parents=True, exist_ok=True)
        app_ignore.write_bytes(archive_ignore)

    # CI should fail fast rather than wait for an interactive keypress.
    build_script = ROOT / "build.bat"
    if build_script.is_file():
        build_text = build_script.read_text(encoding="utf-8-sig")
        build_text = build_text.replace("\npause\n", "\nif not defined CI pause\n")
        build_script.write_text(build_text, encoding="utf-8")

    # Remove the uploaded archive from the Git tree after successful extraction.
    archive_dir = ARCHIVE.parent
    ARCHIVE.unlink()
    keep_file = archive_dir / ".gitkeep"
    if keep_file.exists():
        keep_file.unlink()
    try:
        archive_dir.rmdir()
    except OSError:
        pass

    report = ROOT / "docs" / "SOURCE_IMPORT_RU.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(
        "# Импорт исходников Cloud Agent 1.2.0\n\n"
        f"- SHA-256 архива проверен: {digest}.\n"
        f"- Импортировано файлов исходного комплекта: {len(prepared)}.\n"
        f"- Распакованный объём проверенных файлов: {total} байт.\n"
        "- Текущие инструкции из chatgpt-cloud-agent сохранены и не заменялись архивными копиями.\n"
        "- Пользовательские ключи, конфигурации, журналы, статистика и загруженный runtime не включены.\n"
        "- CI и release workflow нового репозитория сохранены отдельно.\n",
        encoding="utf-8",
    )

    print(f"Imported {len(prepared)} source files ({total} bytes); archive SHA-256 verified.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
