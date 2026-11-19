from __future__ import annotations

import json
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


def _download(url: str, destination: Path, progress: Progress | None = None, label: str = "Загрузка") -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "OpenAI-Cloud-Agent/1.1"})
    with urllib.request.urlopen(request, timeout=60) as response:
        total = int(response.headers.get("Content-Length") or 0)
        current = 0
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("wb") as stream:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                stream.write(chunk)
                current += len(chunk)
                _notify(progress, f"{label}: {current // (1024 * 1024)} МиБ", current, total)
    if not destination.is_file() or destination.stat().st_size == 0:
        raise RuntimeError(f"Загрузка не дала файл: {url}")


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


def _run_checked(command: list[str], *, cwd: Path | None = None) -> str:
    flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) if os.name == "nt" else 0
    result = subprocess.run(
        command, cwd=str(cwd) if cwd else None, capture_output=True,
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


def ensure_runtime(progress: Progress | None = None, root: Path = SANDBOX_ROOT) -> Path:
    """Install the portable Python/Selenium/browser runtime on first launch."""
    if os.name != "nt":
        raise RuntimeError("Автоматическая установка runtime предусмотрена для Windows x64.")
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    install_sandbox_helpers(root)
    with tempfile.TemporaryDirectory(prefix=".cloud_agent_setup_", dir=root) as raw_temp:
        temp = Path(raw_temp)
        _ensure_python(root, temp, progress)
        _ensure_browser(root, temp, progress)
    _notify(progress, "Локальная песочница готова.")
    return root
