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
TOKEN_RE = re.compile(rb"(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{20,}")
PRIVATE_KEY_RE = re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")


def fail(message: str) -> None:
    raise SystemExit(f"IMPORT REFUSED: {message}")


def safe_target(name: str) -> tuple[Path | None, bool]:
    if not name or "\\" in name or name.startswith("/"):
        fail(f"unsafe archive path: {name!r}")
    pure = PurePosixPath(name)
    if any(part in ("", ".", "..") for part in pure.parts) or ":" in pure.parts[0]:
        fail(f"unsafe archive path: {name!r}")
    normalized = pure.as_posix()
    if normalized.startswith(FORBIDDEN_PREFIXES):
        fail(f"runtime folder is not allowed in source: {normalized}")
    base = pure.name.lower()
    if (base in FORBIDDEN_NAMES or base.startswith((".env.", "cloud_agent.log", "cloud_agent_crash.log"))
            or pure.suffix.lower() in {".pfx", ".p12", ".token", ".key"}):
        fail(f"local credential or user-data file is not allowed: {normalized}")
    if normalized.endswith((".pyc", ".pyo")) or "__pycache__" in pure.parts:
        return None, False
    if normalized == "README.md":
        return ROOT / "docs" / "APP_README_RU.md", False
    if normalized == "IMPORT_TO_GITHUB_RU.md":
        return None, False
    if normalized.startswith(".github/workflows/"):
        # Keep the separately reviewed repository CI/release workflows.
        return None, False
    return ROOT.joinpath(*pure.parts), False


def main() -> int:
    if not ARCHIVE.is_file():
        fail("upload source-bundle/CloudAgent_App_Source_1.2.0.zip to the repository first")
    digest = hashlib.sha256(ARCHIVE.read_bytes()).hexdigest()
    if digest != EXPECTED_SHA256:
        fail(f"source archive SHA-256 mismatch: {digest}")

    extracted = 0
    total = 0
    with zipfile.ZipFile(ARCHIVE) as archive:
        infos = [i for i in archive.infolist() if not i.is_dir()]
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
            target, _ = safe_target(info.filename)
            if target is None:
                continue
            data = archive.read(info)
            if TOKEN_RE.search(data) or PRIVATE_KEY_RE.search(data):
                fail(f"possible embedded credential/private key detected in {info.filename}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            extracted += 1

    # Preserve this repository's README and replace only its import-status section.
    readme = ROOT / "README.md"
    text = readme.read_text(encoding="utf-8")
    start = "## Статус импорта"
    end = "## Важно: обновлятор ещё не включён"
    if start in text and end in text:
        before, rest = text.split(start, 1)
        _, after = rest.split(end, 1)
        text = before + (
            "## Исходники
\n"
            "Исходный комплект версии **1.2.0** импортирован в репозиторий: "
            "`app/`, `sandbox/`, `tests/`, сборочные сценарии и документация. "
            "Windows CI и пробная сборка EXE выполняются workflow импорта.\n\n"
        ) + end + after
        readme.write_text(text, encoding="utf-8")

    source_dir = ARCHIVE.parent
    ARCHIVE.unlink()
    try:
        source_dir.rmdir()
    except OSError:
        pass

    import_guide = ROOT / "IMPORT_TO_GITHUB_RU.md"
    if import_guide.exists():
        import_guide.unlink()

    report = ROOT / "docs" / "SOURCE_IMPORT_RU.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(
        "# Импорт исходников Cloud Agent 1.2.0\n\n"
        f"- SHA-256 исходного архива проверен: `{digest}`.\n"
        f"- Импортировано файлов: {extracted}.\n"
        f"- Распакованный объём: {total} байт.\n"
        "- Конфигурации пользователя, токены, журналы, статистика и загруженный runtime не импортируются.\n"
        "- Отдельные CI/release workflow нового репозитория сохраняются без замены.\n",
        encoding="utf-8",
    )
    print(f"Imported {extracted} source files ({total} bytes); archive hash verified.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
