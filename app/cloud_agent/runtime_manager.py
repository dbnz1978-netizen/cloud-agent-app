from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
from typing import Callable

from app.core.paths import SANDBOX_ROOT

PYTHON_VERSION = "3.13.17"
NODE_VERSION = "26.14.0"
NODE_NPM_VERSION = "11.21.3"
NODE_ARCHIVE_NAME = f"node-v{NODE_VERSION}-win-x64.zip"
NODE_DOWNLOAD_URL = f"https://nodejs.org/download/release/v{NODE_VERSION}/{NODE_ARCHIVE_NAME}"
NODE_SHASUMS_URL = f"https://nodejs.org/download/release/v{NODE_VERSION}/SHASUMS256.txt"
GIT_VERSION = "2.56.1.windows.2"
GIT_ARCHIVE_NAME = "MinGit-2.56.1.2-64-bit.zip"
GIT_DOWNLOAD_URL = "https://github.com/git-for-windows/git/releases/download/v2.56.1.windows.2/MinGit-2.56.1.2-64-bit.zip"
GIT_ARCHIVE_SHA256 = "e9a9cad9be796c049d2bf709aadb728d85615011675b8e0c67548bda66f30d28"
MAX_TOOL_ARCHIVE_BYTES = 120 * 1024 * 1024
CHROME_FOR_TESTING_JSON = "https://googlechromelabs.github.io/chrome-for-testing/last-known-good-versions-with-downloads.json"
PYTHON_EMBED_URL = f"https://www.python.org/ftp/python/{PYTHON_VERSION}/python-{PYTHON_VERSION}-embed-amd64.zip"
GET_PIP_URL = "https://bootstrap.pypa.io/get-pip.py"
REQUIRED_HELPERS = (
    "handler.py", "sbx.py", "sbx_ipc.py", "shared_client.py",
    "appcontainer_runner.py", "appcontainer_broker.py", "network_gateway.py",
)
Progress = Callable[[str, int, int], None]
_VERSION_RE = re.compile(r"(?<!\d)(\d+\.\d+\.\d+\.\d+)(?!\d)")


def _notify(progress: Progress | None, message: str, current: int = 0, total: int = 0) -> None:
    if progress:
        progress(message, current, total)


def _bundled_sandbox_dir() -> Path:
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    else:
        base = Path(__file__).resolve().parents[2]
    return base / "sandbox"


def install_sandbox_helpers(destination: Path = SANDBOX_ROOT) -> None:
    source = _bundled_sandbox_dir()
    destination.mkdir(parents=True, exist_ok=True)
    for name in REQUIRED_HELPERS:
        item = source / name
        if not item.is_file():
            raise RuntimeError(f"В сборке отсутствует обязательный компонент песочницы: sandbox/{name}")
        target = destination / name
        if not target.is_file() or target.read_bytes() != item.read_bytes():
            temp = target.with_suffix(target.suffix + ".tmp")
            shutil.copy2(item, temp)
            os.replace(temp, target)


def _download(
    url: str,
    destination: Path,
    progress: Progress | None = None,
    label: str = "Загрузка",
    max_bytes: int | None = None,
) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "CloudAgent-Portable-Runtime/1.27"})
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            total = int(response.headers.get("Content-Length") or 0)
            if max_bytes is not None and total > max_bytes:
                raise RuntimeError(f"Загружаемый архив превышает допустимый размер: {total} байт.")
            current = 0
            with destination.open("wb") as stream:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    current += len(chunk)
                    if max_bytes is not None and current > max_bytes:
                        raise RuntimeError("Загружаемый архив превысил допустимый размер.")
                    stream.write(chunk)
                    _notify(progress, f"{label}: {current // (1024 * 1024)} МиБ", current, total)
    except Exception:
        try:
            destination.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    if not destination.is_file() or destination.stat().st_size == 0:
        raise RuntimeError(f"Загрузка не дала файл: {url}")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_from_listing(contents: str, filename: str) -> str:
    for line in str(contents or "").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[-1].lstrip("*") == filename:
            digest = parts[0].lower()
            if re.fullmatch(r"[0-9a-f]{64}", digest):
                return digest
            raise RuntimeError(f"В официальном SHA256-списке Node.js указана неверная сумма для {filename}.")
    raise RuntimeError(f"В официальном SHA256-списке Node.js нет файла {filename}.")


def _fetch_node_archive_sha256() -> str:
    request = urllib.request.Request(
        NODE_SHASUMS_URL,
        headers={"User-Agent": "CloudAgent-Portable-Runtime/1.27"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        contents = response.read(512 * 1024 + 1)
    if len(contents) > 512 * 1024:
        raise RuntimeError("Официальный SHA256-список Node.js неожиданно велик.")
    try:
        return _sha256_from_listing(contents.decode("ascii"), NODE_ARCHIVE_NAME)
    except UnicodeDecodeError as exc:
        raise RuntimeError("Официальный SHA256-список Node.js имеет неверную кодировку.") from exc


def _verify_download(path: Path, expected_sha256: str, label: str) -> None:
    actual = _sha256_file(path)
    if actual.lower() != str(expected_sha256).strip().lower():
        raise RuntimeError(
            f"Проверка SHA-256 не пройдена для {label}: "
            f"ожидалось {expected_sha256}, получено {actual}. Установка отменена."
        )


def _safe_extract(archive: Path, destination: Path) -> None:
    root = destination.resolve()
    with zipfile.ZipFile(archive) as zf:
        for member in zf.infolist():
            raw_name = str(member.filename or "")
            name = PurePosixPath(raw_name)
            mode = (member.external_attr >> 16) & 0o170000
            if (not raw_name or "\\" in raw_name or name.is_absolute()
                    or (name.parts and ":" in name.parts[0])
                    or any(part in {"..", ""} for part in name.parts)
                    or stat.S_ISLNK(mode)):
                raise RuntimeError(f"Архив содержит недопустимый путь или ссылку: {member.filename}")
            target = (destination / Path(*name.parts)).resolve()
            if root not in target.parents and target != root:
                raise RuntimeError(f"Архив выходит за пределы папки установки: {member.filename}")
            if member.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member) as source, target.open("wb") as output:
                    shutil.copyfileobj(source, output)


def _run_checked(
    command: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> str:
    flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) if os.name == "nt" else 0
    result = subprocess.run(
        command, cwd=str(cwd) if cwd else None, env=env, capture_output=True,
        text=True, encoding="utf-8", errors="replace", timeout=900,
        creationflags=flags,
    )
    if result.returncode:
        detail = (result.stdout + "\n" + result.stderr).strip()[-4000:]
        raise RuntimeError(f"Команда завершилась с кодом {result.returncode}: {' '.join(command[:4])}\n{detail}")
    return (result.stdout or result.stderr).strip()


def _python_ready(python_exe: Path) -> bool:
    try:
        _run_checked([str(python_exe), "-c", "import selenium, requests; print(selenium.__version__)"])
        return True
    except Exception:
        return False


def _ensure_python(root: Path, temp: Path, progress: Progress | None) -> None:
    python_dir = root / "python"
    libs_dir = root / "libs"
    python_exe = python_dir / "python.exe"
    python_dir.mkdir(parents=True, exist_ok=True)
    libs_dir.mkdir(parents=True, exist_ok=True)
    pth = python_dir / "python313._pth"
    pth.write_text("python313.zip\n.\n..\n..\\libs\nimport site\n", encoding="ascii")

    if not python_exe.is_file():
        _notify(progress, f"Загружаю встроенный Python {PYTHON_VERSION} x64…")
        archive = temp / "python-embed.zip"
        _download(PYTHON_EMBED_URL, archive, progress, "Python")
        _safe_extract(archive, python_dir)
        if not python_exe.is_file():
            raise RuntimeError("Архив Python загружен, но python.exe не найден.")
        pth.write_text("python313.zip\n.\n..\n..\\libs\nimport site\n", encoding="ascii")

    if _python_ready(python_exe):
        _notify(progress, "Встроенный Python и Selenium уже установлены.")
        return

    _notify(progress, "Устанавливаю pip и Selenium…")
    get_pip = temp / "get-pip.py"
    _download(GET_PIP_URL, get_pip, progress, "Загрузчик pip")
    _run_checked([str(python_exe), str(get_pip), "--disable-pip-version-check", "--target", str(libs_dir)])
    _run_checked([
        str(python_exe), "-m", "pip", "install", "--disable-pip-version-check",
        "--no-warn-script-location", "--upgrade", "--target", str(libs_dir), "selenium", "requests",
    ])
    if not _python_ready(python_exe):
        raise RuntimeError("Python запущен, но Selenium не прошёл проверку импорта.")


def _stable_downloads() -> tuple[str, str, str]:
    request = urllib.request.Request(CHROME_FOR_TESTING_JSON, headers={"User-Agent": "OpenAI-Cloud-Agent/1.1"})
    with urllib.request.urlopen(request, timeout=30) as response:
        data = json.loads(response.read(4 * 1024 * 1024).decode("utf-8"))
    stable = data.get("channels", {}).get("Stable") or {}
    version = str(stable.get("version") or "")
    downloads = stable.get("downloads") or {}

    def find_url(kind: str) -> str:
        items = downloads.get(kind) or []
        item = next((entry for entry in items if entry.get("platform") == "win64"), None)
        if not item or not item.get("url"):
            raise RuntimeError(f"Chrome for Testing не вернул ссылку win64 для {kind}.")
        return str(item["url"])

    if not version:
        raise RuntimeError("Не удалось определить стабильную версию Chrome for Testing.")
    return version, find_url("chrome"), find_url("chromedriver")


def _binary_version(path: Path, args: list[str]) -> str:
    try:
        return _run_checked([str(path), *args])
    except Exception:
        return ""


def _extract_version(output: str) -> str:
    """Extract the four-part product version, ignoring ChromeDriver's commit hash.

    Example: ``ChromeDriver 158.0.8127.36 (14d6...-refs/branch-heads/8127@{#1691})``.
    Splitting on whitespace and taking the final token is incorrect because the
    final token is the source revision, not the product version.
    """
    match = _VERSION_RE.search(output or "")
    return match.group(1) if match else ""


def _browser_versions_match(chrome_output: str, driver_output: str) -> bool:
    chrome_version = _extract_version(chrome_output)
    driver_version = _extract_version(driver_output)
    return bool(chrome_version and driver_version and chrome_version == driver_version)


def _ensure_browser(root: Path, temp: Path, progress: Progress | None) -> None:
    browser_dir = root / "browser"
    chrome_dir = browser_dir / "chrome"
    chrome_exe = chrome_dir / "chrome.exe"
    driver_exe = browser_dir / "chromedriver.exe"
    chrome_version = _binary_version(chrome_exe, ["--version"]) if chrome_exe.is_file() else ""
    driver_version = _binary_version(driver_exe, ["--version"]) if driver_exe.is_file() else ""
    if _browser_versions_match(chrome_version, driver_version):
        _notify(progress, f"Браузер уже установлен: {_extract_version(chrome_version)}")
        return

    version, chrome_url, driver_url = _stable_downloads()
    _notify(progress, f"Загружаю Chrome for Testing {version} x64…")
    chrome_zip = temp / "chrome-win64.zip"
    driver_zip = temp / "chromedriver-win64.zip"
    _download(chrome_url, chrome_zip, progress, "Chrome")
    _notify(progress, f"Загружаю ChromeDriver {version} x64…")
    _download(driver_url, driver_zip, progress, "ChromeDriver")

    chrome_extract = temp / "chrome-extract"
    driver_extract = temp / "driver-extract"
    _safe_extract(chrome_zip, chrome_extract)
    _safe_extract(driver_zip, driver_extract)
    extracted_chrome = chrome_extract / "chrome-win64"
    extracted_driver = driver_extract / "chromedriver-win64" / "chromedriver.exe"
    if not (extracted_chrome / "chrome.exe").is_file() or not extracted_driver.is_file():
        raise RuntimeError("В архивах Chrome for Testing не найдены ожидаемые EXE-файлы.")
    if chrome_dir.exists():
        shutil.rmtree(chrome_dir, ignore_errors=True)
    shutil.copytree(extracted_chrome, chrome_dir)
    browser_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(extracted_driver, driver_exe)

    chrome_version = _binary_version(chrome_exe, ["--version"])
    driver_version = _binary_version(driver_exe, ["--version"])
    if not _browser_versions_match(chrome_version, driver_version):
        raise RuntimeError(
            "Версии Chrome и ChromeDriver не совпали: "
            f"{_extract_version(chrome_version) or 'не удалось определить'} / "
            f"{_extract_version(driver_version) or 'не удалось определить'}. "
            f"Вывод Chrome: {chrome_version!r}; вывод ChromeDriver: {driver_version!r}"
        )



def _is_link_or_junction(path: Path) -> bool:
    return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())


def _remove_managed_directory(path: Path) -> None:
    path = Path(path)
    if _is_link_or_junction(path):
        raise RuntimeError(f"Отказано в удалении символической ссылки или junction: {path}")
    if path.exists():
        if not path.is_dir():
            raise RuntimeError(f"Вместо папки инструмента найден другой объект: {path}")
        shutil.rmtree(path)


def _install_managed_directory(source: Path, destination: Path, root: Path) -> None:
    """Replace one app-managed tool directory atomically and retain rollback on failure."""
    source = Path(source)
    destination = Path(destination)
    root = Path(root)
    if not source.is_dir() or _is_link_or_junction(source):
        raise RuntimeError(f"Не найдена безопасная распакованная папка инструмента: {source}")
    root.mkdir(parents=True, exist_ok=True)
    staged = root / f".{destination.name}.installing"
    backup = root / f".{destination.name}.previous"
    for path in (staged, backup, destination):
        if _is_link_or_junction(path):
            raise RuntimeError(f"Путь инструмента является ссылкой или junction: {path}")
    if staged.exists():
        _remove_managed_directory(staged)
    if backup.exists() and not destination.exists():
        os.replace(backup, destination)
    elif backup.exists():
        _remove_managed_directory(backup)

    shutil.copytree(source, staged)
    had_previous = destination.exists()
    if had_previous:
        os.replace(destination, backup)
    try:
        os.replace(staged, destination)
    except Exception:
        if had_previous and backup.exists() and not destination.exists():
            os.replace(backup, destination)
        raise
    if backup.exists():
        _remove_managed_directory(backup)


def _node_executable(root: Path) -> Path:
    return Path(root) / "node" / "node.exe"


def _npm_cli(root: Path) -> Path:
    return Path(root) / "node" / "node_modules" / "npm" / "bin" / "npm-cli.js"


def _node_ready(root: Path) -> bool:
    node = _node_executable(root)
    npm_cli = _npm_cli(root)
    npm_cmd = Path(root) / "node" / "npm.cmd"
    if not node.is_file() or not npm_cli.is_file() or not npm_cmd.is_file():
        return False
    try:
        node_version = _run_checked([str(node), "--version"])
        npm_version = _run_checked([str(node), str(npm_cli), "--version"])
    except Exception:
        return False
    return node_version.strip() == f"v{NODE_VERSION}" and npm_version.strip() == NODE_NPM_VERSION


def _prepare_npm_environment(root: Path) -> None:
    node_dir = Path(root) / "node"
    node_dir.mkdir(parents=True, exist_ok=True)
    for name in ("npmrc", "npm-global.npmrc"):
        (node_dir / name).touch(exist_ok=True)
    (Path(root) / "npm-global").mkdir(parents=True, exist_ok=True)


def _ensure_node(root: Path, temp: Path, progress: Progress | None) -> None:
    node_dir = Path(root) / "node"
    if _node_ready(root):
        _prepare_npm_environment(root)
        _notify(progress, f"Node.js {NODE_VERSION} и npm {NODE_NPM_VERSION} уже готовы.")
        return

    _notify(progress, f"Загружаю Node.js {NODE_VERSION} LTS x64…")
    expected = _fetch_node_archive_sha256()
    archive = Path(temp) / NODE_ARCHIVE_NAME
    _download(NODE_DOWNLOAD_URL, archive, progress, "Node.js", max_bytes=MAX_TOOL_ARCHIVE_BYTES)
    _verify_download(archive, expected, NODE_ARCHIVE_NAME)
    extracted = Path(temp) / "node-extract"
    _safe_extract(archive, extracted)
    source = extracted / f"node-v{NODE_VERSION}-win-x64"
    for required in ("node.exe", "npm.cmd", "node_modules/npm/bin/npm-cli.js"):
        if not (source / required).is_file():
            raise RuntimeError(f"В архиве Node.js отсутствует обязательный файл: {required}")
    _install_managed_directory(source, node_dir, Path(root))
    _prepare_npm_environment(root)
    if not _node_ready(root):
        raise RuntimeError("Node.js/npm распакованы, но проверка версий не пройдена.")
    _notify(progress, f"Node.js {NODE_VERSION} и npm {NODE_NPM_VERSION} установлены.")


def _git_executable(root: Path) -> Path | None:
    git_root = Path(root) / "git"
    for relative in ("cmd/git.exe", "mingw64/bin/git.exe"):
        candidate = git_root / Path(relative)
        if candidate.is_file() and not _is_link_or_junction(candidate):
            return candidate
    return None


def _git_environment(root: Path) -> dict[str, str]:
    root = Path(root)
    git_root = root / "git"
    entries = [git_root / "cmd", git_root / "mingw64" / "bin", git_root / "usr" / "bin"]
    paths = [str(path) for path in entries if path.is_dir() and not _is_link_or_junction(path)]
    env = os.environ.copy()
    if paths:
        env["PATH"] = os.pathsep.join([*paths, str(env.get("PATH") or "")])
    git_home = root / "git-home"
    git_home.mkdir(parents=True, exist_ok=True)
    env["GIT_CONFIG_GLOBAL"] = str(git_home / ".gitconfig")
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git_ready(root: Path) -> bool:
    executable = _git_executable(root)
    if executable is None:
        return False
    try:
        output = _run_checked([str(executable), "--version"], env=_git_environment(root))
    except Exception:
        return False
    return output.strip() == f"git version {GIT_VERSION}"


def _ensure_git(root: Path, temp: Path, progress: Progress | None) -> None:
    git_dir = Path(root) / "git"
    if _git_ready(root):
        _notify(progress, f"Git for Windows {GIT_VERSION} уже готов.")
        return

    _notify(progress, f"Загружаю переносимый Git for Windows {GIT_VERSION} x64…")
    archive = Path(temp) / GIT_ARCHIVE_NAME
    _download(GIT_DOWNLOAD_URL, archive, progress, "Git", max_bytes=MAX_TOOL_ARCHIVE_BYTES)
    _verify_download(archive, GIT_ARCHIVE_SHA256, GIT_ARCHIVE_NAME)
    extracted = Path(temp) / "git-extract"
    _safe_extract(archive, extracted)
    if not (extracted / "cmd" / "git.exe").is_file() and not (
        extracted / "mingw64" / "bin" / "git.exe"
    ).is_file():
        raise RuntimeError("В архиве MinGit не найден исполняемый файл git.exe.")
    _install_managed_directory(extracted, git_dir, Path(root))
    if not _git_ready(root):
        raise RuntimeError("Git распакован, но проверка версии не пройдена.")
    _notify(progress, f"Git for Windows {GIT_VERSION} установлен.")

def ensure_runtime(progress: Progress | None = None, root: Path = SANDBOX_ROOT) -> Path:
    """Prepare the portable Python/browser runtime and optional local build tools."""
    if os.name != "nt":
        raise RuntimeError("Автоматическая установка runtime предусмотрена для Windows x64.")
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    install_sandbox_helpers(root)
    with tempfile.TemporaryDirectory(prefix=".cloud_agent_setup_", dir=root) as raw_temp:
        temp = Path(raw_temp)
        _ensure_python(root, temp, progress)
        _ensure_browser(root, temp, progress)
        # Developer tools are optional for Cloud Agent itself: network failures must
        # not prevent ordinary startup, and each missing tool is retried next launch.
        for label, installer in (("Node.js/npm", _ensure_node), ("Git", _ensure_git)):
            try:
                installer(root, temp, progress)
            except InterruptedError:
                raise
            except Exception as exc:
                logging.exception("Could not prepare optional portable tool %s", label)
                _notify(progress, f"Не удалось установить {label}: {exc}. Cloud Agent продолжит запуск.")
    _notify(progress, "Локальная песочница готова.")
    return root
