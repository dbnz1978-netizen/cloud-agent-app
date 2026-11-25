"""Локальный агент генерации и редактирования изображений через Crazyrouter.

Работает только с API изображений. API key читается исключительно из
context["secrets"]["CRAZYROUTER_API_KEY"]. Секрет не возвращается в отчётах.
Поддерживаются стандартная библиотека Python и OpenAI-совместимые Images API.
"""

from __future__ import annotations

import base64
import binascii
import http.client
import ipaddress
import json
import mimetypes
import re
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path


API_BASE = "https://api.crazyrouter.com/v1"
GENERATIONS_URL = API_BASE + "/images/generations"
EDITS_URL = API_BASE + "/images/edits"

SUPPORTED_MODELS = {
    "gpt-image-2",
    "gpt-image-2.5-sunburst",
    "gpt-image-2.5-flare",
    "nano-banana-2",
    "nano-banana-2.1",
    "nano-banana-pro",
}

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff"}
MAX_INPUT_IMAGE_BYTES = 50 * 1024 * 1024
MAX_OUTPUT_IMAGE_BYTES = 50 * 1024 * 1024
MAX_RESPONSE_BYTES = 80 * 1024 * 1024
DEFAULT_TIMEOUT_SECONDS = 240
MAX_IMAGE_URL_LENGTH = 8192
MAX_IMAGE_REDIRECTS = 5


def _safe_text(value: object, limit: int = 3000) -> str:
    text = str(value or "").strip()
    return text[:limit]


def _http_error_message(exc: urllib.error.HTTPError) -> str:
    try:
        raw = exc.read(16000).decode("utf-8", errors="replace")
        payload = json.loads(raw) if raw else {}
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict):
                message = error.get("message") or error.get("detail") or error.get("code")
            else:
                message = error or payload.get("message") or payload.get("detail")
            if message:
                return _safe_text(message)
        return _safe_text(raw or exc.reason)
    except Exception:
        return _safe_text(exc.reason)


def _request_json(url: str, api_key: str, payload: dict, timeout: int) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(
            f"Crazyrouter вернул HTTP {exc.code}: {_http_error_message(exc).replace(api_key, '[REDACTED]')}"
        ) from None
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        raise RuntimeError(
            f"Не удалось связаться с Crazyrouter: {type(exc).__name__}: {exc}"
        ) from None
    if len(raw) > MAX_RESPONSE_BYTES:
        raise RuntimeError("Ответ Crazyrouter превышает допустимый размер 80 МиБ.")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise RuntimeError("Crazyrouter вернул ответ, который не удалось прочитать как JSON.") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("Crazyrouter вернул неожиданный формат ответа.")
    return parsed


def _multipart_body(fields: dict[str, str], file_parts: list[tuple[str, str, bytes, str]]) -> tuple[bytes, str]:
    boundary = "----CloudAgentCrazyrouter" + uuid.uuid4().hex
    chunks: list[bytes] = []
    marker = boundary.encode("ascii")
    for name, value in fields.items():
        chunks.extend([
            b"--" + marker + b"\r\n",
            f'Content-Disposition: form-data; name="{name}"\r\n'.encode("utf-8"),
            b"Content-Type: text/plain; charset=utf-8\r\n\r\n",
            str(value).encode("utf-8"),
            b"\r\n",
        ])
    for field_name, filename, data, content_type in file_parts:
        safe_name = filename.replace('"', "_").replace("\r", "_").replace("\n", "_")
        chunks.extend([
            b"--" + marker + b"\r\n",
            f'Content-Disposition: form-data; name="{field_name}"; filename="{safe_name}"\r\n'.encode("utf-8"),
            f"Content-Type: {content_type}\r\n\r\n".encode("ascii"),
            data,
            b"\r\n",
        ])
    chunks.extend([b"--" + marker + b"--\r\n"])
    return b"".join(chunks), "multipart/form-data; boundary=" + boundary


def _request_multipart(api_key: str, fields: dict[str, str], file_parts: list[tuple[str, str, bytes, str]], timeout: int) -> dict:
    body, content_type = _multipart_body(fields, file_parts)
    request = urllib.request.Request(
        EDITS_URL,
        data=body,
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": content_type,
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(
            f"Crazyrouter вернул HTTP {exc.code} при редактировании: {_http_error_message(exc).replace(api_key, '[REDACTED]')}"
        ) from None
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        raise RuntimeError(
            f"Не удалось связаться с Crazyrouter: {type(exc).__name__}: {exc}"
        ) from None
    if len(raw) > MAX_RESPONSE_BYTES:
        raise RuntimeError("Ответ Crazyrouter превышает допустимый размер 80 МиБ.")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise RuntimeError("Crazyrouter вернул ответ, который не удалось прочитать как JSON.") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("Crazyrouter вернул неожиданный формат ответа.")
    return parsed


def _image_magic(data: bytes) -> tuple[str, str] | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp", ".webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif", ".gif"
    if data.startswith(b"BM"):
        return "image/bmp", ".bmp"
    return None


def _parse_external_image_url(url: str) -> tuple[urllib.parse.SplitResult, str, int]:
    """Validate an arbitrary public HTTP(S) image URL without trusting its hostname."""
    if not isinstance(url, str) or not url or len(url) > MAX_IMAGE_URL_LENGTH:
        raise RuntimeError("Ссылка на изображение пуста или превышает допустимую длину.")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in url):
        raise RuntimeError("Ссылка на изображение содержит управляющие символы.")

    try:
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme.lower()
        if scheme not in {"http", "https"}:
            raise RuntimeError("Для загрузки изображения разрешены только публичные HTTP/HTTPS-ссылки.")
        if parsed.username is not None or parsed.password is not None:
            raise RuntimeError("Ссылки с логином или паролем не разрешены.")

        host = (parsed.hostname or "").rstrip(".")
        if not host or "%" in host:
            raise RuntimeError("В ссылке на изображение указан недопустимый адрес сервера.")

        expected_port = 443 if scheme == "https" else 80
        explicit_port = parsed.port
        port = explicit_port or expected_port
        if port != expected_port:
            raise RuntimeError("Для загрузки изображений разрешены стандартные HTTP-порты 80 и 443.")

        try:
            ipaddress.ip_address(host)
        except ValueError:
            host = host.encode("idna").decode("ascii").lower()
            if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
                raise RuntimeError("Локальные и внутренние домены не разрешены для загрузки изображений.")
            labels = host.split(".")
            if len(host) > 253 or any(
                not label or len(label) > 63 or label.startswith("-") or label.endswith("-")
                or not re.fullmatch(r"[a-z0-9-]+", label)
                for label in labels
            ):
                raise RuntimeError("В ссылке на изображение указан некорректный домен.")
    except RuntimeError:
        raise
    except (ValueError, UnicodeError):
        raise RuntimeError("В ссылке на изображение указан некорректный порт, домен или адрес.") from None

    return parsed, host, port


def _resolve_public_image_ip(host: str, port: int) -> str:
    """Resolve once and accept only globally routable addresses; callers connect to this IP."""
    try:
        try:
            literal = ipaddress.ip_address(host)
            addresses = [str(literal)]
        except ValueError:
            records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            addresses = []
            for record in records:
                raw_address = str(record[4][0]).split("%", 1)[0]
                if raw_address not in addresses:
                    addresses.append(raw_address)

        if not addresses:
            raise RuntimeError("Домен ссылки на изображение не разрешается в публичный IP-адрес.")

        for address in addresses:
            ip = ipaddress.ip_address(address)
            if not ip.is_global or ip.is_multicast or ip.is_unspecified:
                raise RuntimeError("Загрузка с локальных, частных и специальных IP-адресов запрещена.")
        return addresses[0]
    except RuntimeError:
        raise
    except (OSError, ValueError):
        raise RuntimeError("Не удалось безопасно проверить DNS/IP-адрес сервера изображения.") from None


def _download_image_url(url: str, timeout: int) -> tuple[bytes, str]:
    current_url = url

    for redirect_number in range(MAX_IMAGE_REDIRECTS + 1):
        parsed, host, port = _parse_external_image_url(current_url)
        connect_ip = _resolve_public_image_ip(host, port)

        path = urllib.parse.quote(parsed.path or "/", safe="/%:@!$&'()*+,;=-._~")
        query = urllib.parse.quote(parsed.query, safe="!$&'()*+,;=:@/?%-._~")
        request_target = path + (("?" + query) if query else "")
        host_header = f"[{host}]" if ":" in host else host

        connection = None
        pending_socket = None
        try:
            # Connect to the IP address that was just checked. This prevents another DNS
            # lookup from redirecting the request to loopback/private infrastructure.
            pending_socket = socket.create_connection((connect_ip, port), timeout=timeout)
            pending_socket.settimeout(timeout)
            if parsed.scheme.lower() == "https":
                tls_context = ssl.create_default_context()
                pending_socket = tls_context.wrap_socket(pending_socket, server_hostname=host)

            connection = http.client.HTTPConnection(host, port=port, timeout=timeout)
            connection.sock = pending_socket
            pending_socket = None
            connection.putrequest("GET", request_target, skip_host=True, skip_accept_encoding=True)
            connection.putheader("Host", host_header)
            connection.putheader("Accept", "image/*")
            connection.putheader("User-Agent", "CloudAgent-Crazyrouter-ImageFetcher/1.0")
            connection.putheader("Connection", "close")
            connection.endheaders()

            response = connection.getresponse()
            if response.status in {301, 302, 303, 307, 308}:
                location = response.getheader("Location")
                response.close()
                if not location:
                    raise RuntimeError("Внешний сервер изображения вернул перенаправление без адреса.")
                if redirect_number >= MAX_IMAGE_REDIRECTS:
                    raise RuntimeError("Внешний сервер изображения превысил лимит перенаправлений.")
                try:
                    current_url = urllib.parse.urljoin(current_url, location)
                except ValueError:
                    raise RuntimeError("Внешний сервер изображения вернул некорректное перенаправление.") from None
                continue

            if response.status != 200:
                raise RuntimeError(f"Внешний сервер изображения вернул HTTP {response.status}.")

            content_length = response.getheader("Content-Length")
            if content_length:
                try:
                    declared_size = int(content_length)
                except (TypeError, ValueError):
                    raise RuntimeError("Внешний сервер изображения вернул некорректный Content-Length.") from None
                if declared_size < 0 or declared_size > MAX_OUTPUT_IMAGE_BYTES:
                    raise RuntimeError("Готовое изображение превышает лимит 50 МиБ.")

            content_type = str(response.getheader("Content-Type") or "application/octet-stream").split(";", 1)[0].lower()
            data = response.read(MAX_OUTPUT_IMAGE_BYTES + 1)
            if len(data) > MAX_OUTPUT_IMAGE_BYTES:
                raise RuntimeError("Готовое изображение превышает лимит 50 МиБ.")
            return data, content_type
        except RuntimeError:
            raise
        except (OSError, ssl.SSLError, http.client.HTTPException, TimeoutError) as exc:
            raise RuntimeError(
                f"Не удалось скачать готовое изображение с внешнего публичного сервера ({type(exc).__name__})."
            ) from None
        finally:
            if connection is not None:
                connection.close()
            elif pending_socket is not None:
                pending_socket.close()

    raise RuntimeError("Не удалось получить изображение: превышен лимит перенаправлений.")


def _decode_image_item(item: dict, timeout: int) -> tuple[bytes, str]:
    encoded = item.get("b64_json")
    if isinstance(encoded, str) and encoded.strip():
        value = encoded.strip()
        if value.startswith("data:") and "," in value:
            value = value.split(",", 1)[1]
        try:
            data = base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise RuntimeError("Crazyrouter вернул некорректные данные изображения в Base64.") from exc
        if len(data) > MAX_OUTPUT_IMAGE_BYTES:
            raise RuntimeError("Готовое изображение превышает лимит 50 МиБ.")
        return data, "application/octet-stream"
    url = item.get("url")
    if isinstance(url, str) and url.strip():
        return _download_image_url(url.strip(), timeout)
    raise RuntimeError("В ответе Crazyrouter нет ни ссылки, ни данных готового изображения.")


def _extension_for(data: bytes, content_type: str) -> str:
    detected = _image_magic(data)
    if detected:
        return detected[1]
    guessed = mimetypes.guess_extension(content_type or "")
    if guessed in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff"}:
        return ".jpg" if guessed == ".jpeg" else guessed
    raise RuntimeError("Ответ сервиса не похож на поддерживаемый файл изображения.")


def _safe_image_input(input_dir: Path, requested_name: str | None) -> Path:
    if requested_name:
        name = Path(str(requested_name)).name
        if name != str(requested_name).replace("\\", "/").split("/")[-1]:
            raise RuntimeError("В имени входного изображения указан недопустимый путь.")
        candidate = input_dir / name
        if candidate.suffix.lower() not in IMAGE_SUFFIXES:
            raise RuntimeError("В качестве исходника можно передать только файл изображения.")
        if not candidate.is_file() or candidate.is_symlink():
            raise RuntimeError(f"Входное изображение не найдено: {name}")
        return candidate

    candidates = sorted(
        (item for item in input_dir.iterdir() if item.is_file() and not item.is_symlink() and item.suffix.lower() in IMAGE_SUFFIXES),
        key=lambda item: item.name.casefold(),
    )
    if not candidates:
        raise RuntimeError("Для редактирования приложи исходное изображение к заданию агента.")
    if len(candidates) > 1:
        raise RuntimeError(
            "К заданию приложено несколько изображений. Укажи в parameters.input_file имя того файла, который нужно изменить. "
            "Для этой версии агент отправляет одно исходное изображение за запрос."
        )
    return candidates[0]


def run(context: dict) -> dict:
    """Create a new image or edit one supplied image, saving outputs to output_dir."""
    parameters = context.get("parameters")
    if not isinstance(parameters, dict):
        raise RuntimeError("Параметры задания должны быть JSON-объектом.")

    secrets = context.get("secrets")
    if not isinstance(secrets, dict):
        secrets = {}
    api_key = str(secrets.get("CRAZYROUTER_API_KEY") or "").strip()
    if not api_key:
        raise RuntimeError("Не задан CRAZYROUTER_API_KEY. Открой агента и добавь ключ Crazyrouter в локальные секреты.")

    model = str(parameters.get("model") or "gpt-image-2").strip()
    if model not in SUPPORTED_MODELS:
        raise RuntimeError(
            "Указана неподдерживаемая модель. Доступны: " + ", ".join(sorted(SUPPORTED_MODELS))
        )

    prompt = _safe_text(parameters.get("prompt"), 20000)
    if not prompt:
        raise RuntimeError("Не задано описание изображения или изменений (prompt).")

    operation = str(parameters.get("operation") or "generate").strip().lower()
    if operation in {"modify", "fix", "retouch", "inpaint", "image_edit"}:
        operation = "edit"
    if operation not in {"generate", "edit"}:
        raise RuntimeError("operation должен быть generate или edit.")

    try:
        count = int(parameters.get("n", 1))
    except (TypeError, ValueError, OverflowError):
        count = 1
    count = max(1, min(4, count))
    size = str(parameters.get("size") or "1024x1024").strip()
    if len(size) > 32 or not re.fullmatch(r"[A-Za-z0-9:._-]{1,32}", size):
        raise RuntimeError("Параметр size имеет недопустимый формат.")
    try:
        timeout = int(parameters.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS))
    except (TypeError, ValueError, OverflowError):
        timeout = DEFAULT_TIMEOUT_SECONDS
    timeout = max(30, min(900, timeout))

    output_dir = Path(context.get("output_dir") or "").resolve()
    input_dir = Path(context.get("input_dir") or "").resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    input_dir.mkdir(parents=True, exist_ok=True)

    if operation == "generate":
        payload = {
            "model": model,
            "prompt": prompt,
            "n": count,
            "size": size,
        }
        if parameters.get("aspect_ratio"):
            payload["aspect_ratio"] = str(parameters["aspect_ratio"])
        response = _request_json(GENERATIONS_URL, api_key, payload, timeout)
    else:
        source = _safe_image_input(input_dir, parameters.get("input_file"))
        source_data = source.read_bytes()
        if len(source_data) > MAX_INPUT_IMAGE_BYTES:
            raise RuntimeError("Размер исходного изображения превышает лимит 50 МиБ.")
        detected = _image_magic(source_data)
        content_type = detected[0] if detected else (mimetypes.guess_type(source.name)[0] or "application/octet-stream")
        fields = {"model": model, "prompt": prompt, "n": str(count), "size": size}
        file_parts = [("image", source.name, source_data, content_type)]
        mask_name = str(parameters.get("mask_file") or "").strip()
        if mask_name:
            mask = _safe_image_input(input_dir, mask_name)
            mask_data = mask.read_bytes()
            if len(mask_data) > MAX_INPUT_IMAGE_BYTES:
                raise RuntimeError("Размер маски превышает лимит 50 МиБ.")
            mask_detected = _image_magic(mask_data)
            mask_type = mask_detected[0] if mask_detected else (mimetypes.guess_type(mask.name)[0] or "application/octet-stream")
            file_parts.append(("mask", mask.name, mask_data, mask_type))
        response = _request_multipart(api_key, fields, file_parts, timeout)

    data_items = response.get("data")
    if not isinstance(data_items, list) or not data_items:
        message = response.get("error") or response.get("message") or ""
        raise RuntimeError(
            "Crazyrouter не вернул изображения" + (": " + _safe_text(message).replace(api_key, "[REDACTED]") if message else ".")
        )

    saved_files = []
    for index, item in enumerate(data_items[:count], start=1):
        if not isinstance(item, dict):
            continue
        image_data, content_type = _decode_image_item(item, timeout)
        extension = _extension_for(image_data, content_type)
        filename = f"crazyrouter_{model.replace('.', '-')}_{index:02d}{extension}"
        destination = output_dir / filename
        if destination.exists():
            destination = output_dir / f"crazyrouter_{model.replace('.', '-')}_{index:02d}_{uuid.uuid4().hex[:8]}{extension}"
        destination.write_bytes(image_data)
        saved_files.append({
            "name": destination.name,
            "size_bytes": len(image_data),
            "revised_prompt": _safe_text(item.get("revised_prompt"), 1200),
        })

    if not saved_files:
        raise RuntimeError("Ответ Crazyrouter получен, но ни одного корректного изображения сохранить не удалось.")

    return {
        "status": "completed",
        "service": "Crazyrouter",
        "operation": operation,
        "model": model,
        "requested_count": count,
        "saved_count": len(saved_files),
        "files": saved_files,
        "billing_note": "Запрос тарифицируется Crazyrouter по правилам выбранной модели.",
    }
