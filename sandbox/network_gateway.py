"""Trusted network and PHP gateway for AppContainer jobs (Stage 12F2-C/D).

Public web access is read-only GET/HEAD. The separate PHP operation can POST only to
the configured HTTPS /handler.php on the domain encoded in the trusted host-side API
key. Both paths resolve and pin public IP addresses, verify TLS, and never follow
redirects carrying the handler credential. Worker-supplied credentials are forbidden.
"""
from __future__ import annotations

import base64
import http.client
import ipaddress
import json
import re
import socket
import ssl
import stat
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

MAX_URL_LENGTH = 4096
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
# The broker transport caps a complete JSON frame at 256 KiB. Keep the result
# comfortably below that cap, including the response envelope and JSON escaping.
MAX_BROKER_RESULT_BYTES = 1800 * 1024
MAX_REDIRECTS = 4
MAX_PHP_CODE_BYTES = 64 * 1024
MAX_PHP_FORM_BYTES = 1024 * 1024
MAX_PHP_RESPONSE_BYTES = 128 * 1024
MAX_PHP_TIMEOUT_SECONDS = 60
# File operations stay within the authenticated website root. Contents cross IPC
# as Base64; keep each chunk below the 256 KiB named-pipe response/request cap.
MAX_FS_CONTENT_BYTES = 1024 * 1024
MAX_FS_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_FS_TIMEOUT_SECONDS = 120
MAX_HEADER_COUNT = 24
MAX_HEADER_BYTES = 8192
MIN_CA_BUNDLE_BYTES = 16 * 1024
MAX_CA_BUNDLE_BYTES = 4 * 1024 * 1024
ALLOWED_METHODS = frozenset({"GET", "HEAD"})
ALLOWED_REQUEST_HEADERS = frozenset({
    "accept", "accept-language", "if-modified-since", "if-none-match",
    "range", "user-agent",
})
SAFE_RESPONSE_HEADERS = frozenset({
    "content-type", "content-length", "content-encoding", "date",
    "last-modified", "etag", "cache-control", "expires", "server",
})
_BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home", ".test", ".invalid")
_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]{1,64}$")


class NetworkPolicyError(RuntimeError):
    """A URL or request was rejected by the explicit network policy."""


class NetworkGatewayError(RuntimeError):
    """A bounded upstream operation failed."""


def _reject_duplicate_json_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _safe_regular_config(path: Path) -> dict[str, Any]:
    """Read the host-side sandbox config without following links or accepting loose JSON."""
    try:
        info = path.lstat()
    except OSError as exc:
        raise NetworkGatewayError("Sandbox handler configuration is unavailable") from exc
    if path.is_symlink() or getattr(path, "is_junction", lambda: False)() or not stat.S_ISREG(info.st_mode):
        raise NetworkPolicyError("Sandbox handler configuration must be a regular file (links and junctions are forbidden)")
    if info.st_size <= 0 or info.st_size > 64 * 1024:
        raise NetworkPolicyError("Sandbox handler configuration size is invalid")
    try:
        value = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=lambda item: (_ for _ in ()).throw(ValueError("invalid JSON constant")),
        )
    except Exception as exc:
        raise NetworkGatewayError("Sandbox handler configuration could not be parsed") from exc
    if not isinstance(value, dict):
        raise NetworkGatewayError("Sandbox handler configuration format is invalid")
    return value


def _domain_from_handler_key(api_key: str) -> str:
    """Validate the existing three-part key and return only its embedded domain."""
    if not isinstance(api_key, str) or not api_key or len(api_key) > 4096:
        raise NetworkPolicyError("PHP gateway is not configured with a valid handler key")
    if any(ord(ch) < 0x21 or ord(ch) > 0x7e for ch in api_key):
        raise NetworkPolicyError("PHP handler key contains invalid characters")
    parts = api_key.split(".")
    if len(parts) != 3 or not all(parts):
        raise NetworkPolicyError("PHP handler key format is invalid")
    encoded = parts[1]
    try:
        padded = encoded + "=" * (-len(encoded) % 4)
        domain = base64.b64decode(padded, validate=True).decode("utf-8").strip()
    except Exception as exc:
        raise NetworkPolicyError("PHP handler key domain is invalid") from exc
    if (not domain or domain.endswith(".") or any(ch.isspace() for ch in domain)
            or any(ch in domain for ch in "/\\?#@") or "://" in domain):
        raise NetworkPolicyError("PHP handler key domain is invalid")
    try:
        parsed = urllib.parse.urlsplit("https://" + domain)
        if (not parsed.hostname or parsed.netloc != domain or parsed.path or parsed.query
                or parsed.fragment or parsed.port not in (None, 443)):
            raise ValueError("invalid domain")
    except ValueError as exc:
        raise NetworkPolicyError("PHP handler key domain is invalid") from exc
    try:
        ipaddress.ip_address(parsed.hostname)
    except ValueError:
        pass  # The key contains a DNS name, not an IP literal.
    else:
        raise NetworkPolicyError("PHP handler key must contain a DNS name, not an IP literal")
    return domain


def _validate_php_filename(filename: Any) -> str:
    """Require a conservative relative PHP path below the dedicated _sandbox directory."""
    if not isinstance(filename, str) or not filename or len(filename) > 240:
        raise NetworkPolicyError("php(): filename is empty or too long")
    if "\\" in filename or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in filename):
        raise NetworkPolicyError("php(): invalid filename characters")
    parts = filename.split("/")
    if len(parts) < 2 or parts[0] != "_sandbox" or any(part in {"", ".", ".."} for part in parts):
        raise NetworkPolicyError("php(): only relative paths inside _sandbox/ are allowed")
    for part in parts[1:]:
        if len(part) > 80 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", part):
            raise NetworkPolicyError("php(): filename contains an unsupported path segment")
    if not parts[-1].lower().endswith(".php"):
        raise NetworkPolicyError("php(): only .php files are allowed inside _sandbox/")
    return filename


def _validate_php_wrapper(filename: str, code: Any) -> str:
    """Accept only sbx._wrap_php output whose embedded FILE_PATH matches the form field."""
    if not isinstance(code, str):
        raise NetworkPolicyError("php(): code must be a string")
    encoded = code.encode("utf-8", errors="strict")
    if not encoded or len(encoded) > MAX_PHP_CODE_BYTES:
        raise NetworkPolicyError("php(): PHP wrapper must be between 1 byte and 64 KiB")
    if "\x00" in code:
        raise NetworkPolicyError("php(): NUL characters are forbidden")
    match = re.fullmatch(
        r"<\?php\nconst FILE_PATH = '([^']+)';\n"
        r"const FILE_CONTENT = <<< '(EOT_[0-9a-f]{8})'\n.*\n\2;\n?".replace("<<< '", "<<<'"),
        code,
        flags=re.DOTALL,
    )
    if not match or match.group(1) != filename:
        raise NetworkPolicyError("php(): wrapper is invalid or FILE_PATH does not match filename")
    delimiter = match.group(2)
    content_match = re.search(
        r"const FILE_CONTENT = <<<'" + re.escape(delimiter) + r"'\n(.*)\n" + re.escape(delimiter) + r";\n?\Z",
        code,
        flags=re.DOTALL,
    )
    if not content_match or delimiter in content_match.group(1):
        raise NetworkPolicyError("php(): FILE_CONTENT nowdoc delimiter is invalid or collides with code")
    return code



_FS_RESERVED_ROOTS = frozenset({"_sandbox"})
_FS_PROTECTED_CONTROL = frozenset({
    "handler.php", "handler_security.php", "provision_handler_key.php",
    "api_key.php", "api.key", "api_key", "apikey", "secrets.php",
    "secret.php", "credentials.php", "database_credentials.php",
    "db_credentials.php", "database.php", "db.php", "mysql.php", "config.php",
    "wp-config.php", "authorized_keys", "known_hosts",
})
_FS_SECRET_EXTENSIONS = (".pem", ".key", ".p12", ".pfx", ".keystore")
_FS_SECRET_DIRS = frozenset({".ssh", ".gnupg", ".aws", ".azure", ".deepseekchat-handler"})


def _validate_site_file_path(value: Any, *, allow_root: bool = False) -> str:
    if not isinstance(value, str) or len(value) > 1024:
        raise NetworkPolicyError("files: path must be a string of at most 1024 characters")
    if allow_root and value in {"", "."}:
        return ""
    if not value or value.startswith(("/", "\\")) or "\\" in value or ":" in value:
        raise NetworkPolicyError("files: only relative website paths are allowed")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in value) or "\\x00" in value:
        raise NetworkPolicyError("files: path contains control characters")
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise NetworkPolicyError("files: empty, dot and parent path segments are forbidden")
    folded = [part.casefold() for part in parts]
    if folded[0] in _FS_RESERVED_ROOTS:
        raise NetworkPolicyError("files: internal DeepSeekChat directories are protected")
    if any(part in _FS_SECRET_DIRS for part in folded):
        raise NetworkPolicyError("files: credential directories are protected")
    for part in folded:
        if (part in _FS_PROTECTED_CONTROL or part == ".env" or part.startswith(".env.")
                or part.endswith(_FS_SECRET_EXTENSIONS)
                or part.startswith(("id_rsa", "id_ed25519"))
                or re.search(r"(^|[._-])(secret|secrets|credential|credentials|password|passwords|passwd|token|tokens|access[-_]?token|refresh[-_]?token|api[-_]?key|client[-_]?secret|auth)([._-]|$)", part)):
            raise NetworkPolicyError("files: credential, key and handler-control files are protected")
    return value


def _validate_site_files_payload(payload: Any) -> dict[str, Any]:
    """Validate the backward-compatible, versioned Site Files API request envelope."""
    if not isinstance(payload, dict) or not isinstance(payload.get("op"), str):
        raise NetworkPolicyError("files: invalid request envelope")
    op = payload["op"]
    allowed = {
        "ping":{"op"}, "capabilities":{"op"},
        "list":{"op","path","limit","cursor"},
        "walk":{"op","path","limit","cursor","scan_id","max_depth","max_entries","include_hidden"},
        "walk_close":{"op","scan_id"},
        "read":{"op","path","offset","limit"}, "hash":{"op","path"},
        "write":{"op","path","content_base64","create_parents"},
        "upload_begin":{"op","path","total_bytes","sha256","create_parents","overwrite","expected_target_sha256"},
        "upload_chunk":{"op","upload_id","offset","content_base64"},
        "upload_status":{"op","upload_id"}, "upload_commit":{"op","upload_id"}, "upload_abort":{"op","upload_id"},
        "zip_create":{"op","path","destination","overwrite","include_hidden","exclude"},
        "zip_list":{"op","path","limit","cursor"}, "zip_test":{"op","path"},
        "zip_extract":{"op","path","destination","overwrite"},
        "db_ping":{"op"}, "db_schema":{"op","limit","cursor"},
        "db_query":{"op","sql","params","max_rows","offset","max_bytes"},
        "db_execute":{"op","statements","operation_id"}, "db_export_create":{"op"},
        "db_export_read":{"op","export_id","offset","limit"}, "db_export_delete":{"op","export_id"},
        "db_backup_list":{"op","limit","cursor"}, "db_backup_restore":{"op","backup_id"},
        "db_backup_restore_group":{"op","backup_ids"}, "db_backup_delete":{"op","backup_id"},
        "backup_list":{"op","limit","cursor"},
        "backup_restore":{"op","backup_id","destination","expected_target_sha256"},
        "delete":{"op","path"}, "mkdir":{"op","path","parents"}, "rmdir":{"op","path"},
        "copy":{"op","path","destination","create_parents"},
        "move":{"op","path","destination","create_parents"}, "stat":{"op","path"},
    }
    if op not in allowed or set(payload) - allowed[op]:
        raise NetworkPolicyError("files: unsupported operation or request field")
    out = dict(payload)
    if op == "ping":
        return out

    pathless = {
        "capabilities","walk_close","upload_chunk","upload_status","upload_commit","upload_abort",
        "db_ping","db_schema","db_query","db_execute","db_export_create","db_export_read","db_export_delete",
        "db_backup_list","db_backup_restore","db_backup_restore_group","db_backup_delete","backup_list","backup_restore",
    }
    if op not in pathless:
        out["path"] = _validate_site_file_path(
            payload.get("path"), allow_root=(op in {"list","walk","zip_create"})
        )
    if op in {"copy","move","zip_create","zip_extract","backup_restore"}:
        out["destination"] = _validate_site_file_path(payload.get("destination"))

    if op in {"list","zip_list","backup_list","db_backup_list"}:
        limit = payload.get("limit", 100 if op in {"backup_list","db_backup_list"} else 200)
        cursor = payload.get("cursor", 0)
        maximum = 1000 if op == "list" else (500 if op == "zip_list" else 100)
        if type(limit) is not int or not 1 <= limit <= maximum or type(cursor) is not int or cursor < 0:
            raise NetworkPolicyError(f"files.{op}: invalid limit or cursor")
        out["limit"], out["cursor"] = limit, cursor

    if op == "walk":
        limit, cursor = payload.get("limit",200), payload.get("cursor",0)
        depth, entries = payload.get("max_depth",64), payload.get("max_entries",500000)
        hidden, scan = payload.get("include_hidden",True), payload.get("scan_id","")
        if (type(limit) is not int or not 1 <= limit <= 500 or type(cursor) is not int or cursor < 0
            or type(depth) is not int or not 0 <= depth <= 128
            or type(entries) is not int or not 1 <= entries <= 500000
            or type(hidden) is not bool or not isinstance(scan,str)
            or (scan and not re.fullmatch(r"[a-f0-9]{32}",scan))):
            raise NetworkPolicyError("files.walk: invalid scan parameters")
        out.update({"limit":limit,"cursor":cursor,"max_depth":depth,"max_entries":entries,"include_hidden":hidden})
    if op == "walk_close":
        scan_id = payload.get("scan_id")
        if not isinstance(scan_id,str) or not re.fullmatch(r"[a-f0-9]{32}",scan_id):
            raise NetworkPolicyError("files.walk_close: invalid scan_id")

    if op in {"read","db_export_read"}:
        offset, limit = payload.get("offset",0), payload.get("limit",MAX_FS_CONTENT_BYTES)
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= MAX_FS_CONTENT_BYTES:
            raise NetworkPolicyError(f"files.{op}: invalid offset/limit")
        out["offset"],out["limit"] = offset,limit

    if op in {"write","upload_chunk"}:
        encoded = payload.get("content_base64")
        if not isinstance(encoded,str) or len(encoded) > ((MAX_FS_CONTENT_BYTES+2)//3)*4+16:
            raise NetworkPolicyError(f"files.{op}: content missing or greater than 1 MiB")
        try: raw = base64.b64decode(encoded,validate=True)
        except Exception as exc: raise NetworkPolicyError(f"files.{op}: invalid Base64") from exc
        if len(raw)>MAX_FS_CONTENT_BYTES or (op=="upload_chunk" and not raw):
            raise NetworkPolicyError(f"files.{op}: invalid chunk size")
        if op=="write" and type(payload.get("create_parents",True)) is not bool:
            raise NetworkPolicyError("files.write: create_parents must be boolean")
        if op=="upload_chunk":
            if (type(payload.get("offset")) is not int or payload["offset"]<0
                or not isinstance(payload.get("upload_id"),str)
                or not re.fullmatch(r"[a-f0-9]{32}",payload["upload_id"])):
                raise NetworkPolicyError("files.upload_chunk: invalid upload_id/offset")

    if op=="upload_begin":
        total,digest=payload.get("total_bytes"),payload.get("sha256")
        create,overwrite=payload.get("create_parents",True),payload.get("overwrite",False)
        target_hash=payload.get("expected_target_sha256","")
        if (type(total) is not int or total<0 or not isinstance(digest,str) or not re.fullmatch(r"[a-f0-9]{64}",digest)
            or type(create) is not bool or type(overwrite) is not bool or not isinstance(target_hash,str)
            or (target_hash and not re.fullmatch(r"[a-f0-9]{64}",target_hash))):
            raise NetworkPolicyError("files.upload_begin: invalid metadata")
    if op in {"upload_status","upload_commit","upload_abort"}:
        if not isinstance(payload.get("upload_id"),str) or not re.fullmatch(r"[a-f0-9]{32}",payload["upload_id"]):
            raise NetworkPolicyError(f"files.{op}: invalid upload_id")

    if op=="zip_create":
        overwrite,hidden,exclude=payload.get("overwrite",False),payload.get("include_hidden",True),payload.get("exclude",[])
        if type(overwrite) is not bool or type(hidden) is not bool or not isinstance(exclude,list) or len(exclude)>200:
            raise NetworkPolicyError("files.zip_create: invalid options")
        if any(not isinstance(x,str) or len(x)>256 for x in exclude):
            raise NetworkPolicyError("files.zip_create: invalid exclude pattern")
    if op=="zip_extract" and type(payload.get("overwrite",False)) is not bool:
        raise NetworkPolicyError("files.zip_extract: overwrite must be boolean")

    if op=="db_schema":
        limit,cursor=payload.get("limit",50),payload.get("cursor",0)
        if type(limit) is not int or not 1<=limit<=100 or type(cursor) is not int or cursor<0:
            raise NetworkPolicyError("files.db_schema: invalid limit/cursor")
    if op=="db_query":
        sql,params=payload.get("sql"),payload.get("params",[])
        rows,offset,size=payload.get("max_rows",100),payload.get("offset",0),payload.get("max_bytes",128*1024)
        if (not isinstance(sql,str) or not sql.strip() or len(sql.encode("utf-8"))>200000 or not isinstance(params,(list,dict))
            or type(rows) is not int or not 1<=rows<=2000 or type(offset) is not int or offset<0
            or type(size) is not int or not 1024<=size<=128*1024):
            raise NetworkPolicyError("files.db_query: invalid read parameters")
    if op=="db_execute":
        operation_id=payload.get("operation_id")
        if operation_id is not None and (not isinstance(operation_id,str) or not re.fullmatch(r"[A-Za-z0-9._:-]{16,128}",operation_id)):
            raise NetworkPolicyError("files.db_execute: invalid operation_id")
        statements=payload.get("statements")
        if not isinstance(statements,list) or not 1<=len(statements)<=100:
            raise NetworkPolicyError("files.db_execute: expected 1–100 statements")
        for item in statements:
            if isinstance(item,str):
                sql=item
                params=[]
            elif isinstance(item,dict) and set(item) <= {"sql","params"}:
                sql=item.get("sql")
                params=item.get("params",[])
            else:
                raise NetworkPolicyError("files.db_execute: invalid statement shape")
            if (not isinstance(sql,str) or not sql.strip() or len(sql.encode("utf-8"))>200000
                or not isinstance(params,(list,dict))
                or not re.match(r"^\s*(?:INSERT\s+(?:IGNORE\s+)?INTO|REPLACE\s+INTO|UPDATE\s+\S+\s+SET|DELETE\s+FROM)\b",sql,re.IGNORECASE)):
                raise NetworkPolicyError("files.db_execute: only single-table INSERT/REPLACE/UPDATE/DELETE statements are accepted")
    if op=="db_backup_restore_group":
        backup_ids=payload.get("backup_ids")
        if (not isinstance(backup_ids,list) or not 1<=len(backup_ids)<=512
            or any(not isinstance(item,str) or not re.fullmatch(r"[a-f0-9]{32}",item) for item in backup_ids)):
            raise NetworkPolicyError("files.db_backup_restore_group: invalid backup_ids")
    if op in {"db_backup_restore","db_backup_delete"}:
        backup_id=payload.get("backup_id")
        if not isinstance(backup_id,str) or not re.fullmatch(r"[a-f0-9]{32}",backup_id):
            raise NetworkPolicyError(f"files.{op}: invalid backup_id")
    if op in {"db_export_read","db_export_delete"}:
        if not isinstance(payload.get("export_id"),str) or not re.fullmatch(r"[a-f0-9]{32}",payload["export_id"]):
            raise NetworkPolicyError(f"files.{op}: invalid export_id")
    if op=="backup_restore":
        backup=payload.get("backup_id"); expected=payload.get("expected_target_sha256","")
        if (not isinstance(backup,str) or not backup.startswith("private-backups/")
            or ".." in backup.split("/") or "\\" in backup
            or not isinstance(expected,str) or (expected and not re.fullmatch(r"[a-f0-9]{64}",expected))):
            raise NetworkPolicyError("files.backup_restore: invalid backup_id/SHA-256")
    if op=="mkdir" and type(payload.get("parents",True)) is not bool:
        raise NetworkPolicyError("files.mkdir: parents must be boolean")
    if op in {"copy","move"} and type(payload.get("create_parents",True)) is not bool:
        raise NetworkPolicyError("files: create_parents must be boolean")
    return out

def _parse_url(url: str) -> tuple[urllib.parse.SplitResult, str, int, str]:
    if not isinstance(url, str) or not url or len(url) > MAX_URL_LENGTH:
        raise NetworkPolicyError("http(): URL is empty or exceeds 4096 characters")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in url) or "\\" in url:
        raise NetworkPolicyError("http(): URL contains forbidden control characters")
    try:
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme.lower()
        if scheme not in {"http", "https"}:
            raise NetworkPolicyError("http(): only http:// and https:// URLs are allowed")
        if not parsed.hostname or parsed.username is not None or parsed.password is not None:
            raise NetworkPolicyError("http(): URL credentials or missing hostname are forbidden")
        if parsed.fragment:
            # Fragments are client-side only; reject instead of silently changing the URL.
            raise NetworkPolicyError("http(): URL fragments are not allowed")
        host_raw = parsed.hostname.rstrip(".")
        if not host_raw or "%" in host_raw:
            raise NetworkPolicyError("http(): invalid hostname")
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise NetworkPolicyError("http(): malformed URL or port") from exc

    expected_port = 443 if scheme == "https" else 80
    if port != expected_port:
        raise NetworkPolicyError("http(): only standard ports 80 and 443 are allowed")

    try:
        ipaddress.ip_address(host_raw)
        host = host_raw.lower()
    except ValueError:
        try:
            host = host_raw.encode("idna").decode("ascii").lower()
        except UnicodeError as exc:
            raise NetworkPolicyError("http(): invalid IDN hostname") from exc
        if "." not in host or host.endswith(_BLOCKED_SUFFIXES):
            raise NetworkPolicyError("http(): local or single-label hostnames are blocked")
        labels = host.split(".")
        if any(not _HOST_LABEL_RE.fullmatch(label) for label in labels):
            raise NetworkPolicyError("http(): invalid hostname label")
    target = urllib.parse.urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
    if not target.startswith("/") or "\r" in target or "\n" in target:
        raise NetworkPolicyError("http(): invalid request target")
    return parsed, host, port, target


def _is_public_ip(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    # is_global excludes private, loopback, link-local, multicast, unspecified,
    # reserved and documentation ranges on supported Python versions.
    return bool(address.is_global and not (
        address.is_private or address.is_loopback or address.is_link_local
        or address.is_multicast or address.is_reserved or address.is_unspecified
    ))


def resolve_public_addresses(host: str, port: int, resolver: Callable = socket.getaddrinfo) -> list[tuple[int, str]]:
    """Resolve once, reject the whole DNS set if any answer is not globally routable."""
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if not _is_public_ip(str(literal)):
            raise NetworkPolicyError("http(): non-public IP destinations are blocked")
        return [(socket.AF_INET6 if literal.version == 6 else socket.AF_INET, str(literal))]

    try:
        records = resolver(host, port, type=socket.SOCK_STREAM)
    except Exception as exc:
        raise NetworkGatewayError(f"DNS resolution failed: {type(exc).__name__}") from exc
    addresses: list[tuple[int, str]] = []
    seen = set()
    for record in records:
        family, _socktype, _proto, _canonname, sockaddr = record
        if family not in (socket.AF_INET, socket.AF_INET6):
            continue
        address = str(sockaddr[0]).split("%", 1)[0]
        if not _is_public_ip(address):
            raise NetworkPolicyError("http(): DNS returned a non-public IP; request blocked")
        key = (family, address)
        if key not in seen:
            seen.add(key)
            addresses.append(key)
    if not addresses:
        raise NetworkGatewayError("DNS returned no usable address")
    return addresses[:8]


def _validate_headers(headers: Any) -> dict[str, str]:
    if headers is None:
        headers = {}
    if not isinstance(headers, dict) or len(headers) > MAX_HEADER_COUNT:
        raise NetworkPolicyError("http(): request headers must be a small object")
    normalized: dict[str, str] = {}
    total = 0
    for raw_name, raw_value in headers.items():
        name = str(raw_name)
        value = str(raw_value)
        if not _HEADER_NAME_RE.fullmatch(name):
            raise NetworkPolicyError("http(): invalid request header name")
        key = name.casefold()
        if key not in ALLOWED_REQUEST_HEADERS:
            raise NetworkPolicyError(f"http(): request header '{name}' is not allowed")
        if key in normalized:
            raise NetworkPolicyError("http(): duplicate request headers are not allowed")
        if any((ord(ch) < 0x20 and ch != "\t") or ord(ch) == 0x7f for ch in value):
            raise NetworkPolicyError("http(): control characters in request header")
        if len(value) > 1024:
            raise NetworkPolicyError("http(): request header value is too long")
        normalized[key] = value
        total += len(name) + len(value) + 4
    if total > MAX_HEADER_BYTES:
        raise NetworkPolicyError("http(): request headers exceed size limit")
    return normalized




def _fit_result_for_ipc(result: dict[str, Any]) -> dict[str, Any]:
    """Bound the serialized result below the Named Pipe frame limit.

    The HTTP body read limit is intentionally larger than the IPC frame because
    the host may inspect a larger upstream response, but a response cannot be
    serialized back to the worker without accounting for JSON escaping and the
    optional parsed-JSON duplicate. Drop the duplicate first, then truncate text
    by Unicode code point until the exact compact JSON representation fits.
    """
    output = dict(result)

    def encoded_size(value: dict[str, Any]) -> int:
        try:
            return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        except (TypeError, ValueError, RecursionError, UnicodeError) as exc:
            raise NetworkGatewayError("HTTP response could not be encoded for the IPC broker") from exc

    if encoded_size(output) <= MAX_BROKER_RESULT_BYTES:
        return output

    output.pop("json", None)
    output["truncated"] = True
    if encoded_size(output) <= MAX_BROKER_RESULT_BYTES:
        return output

    text = str(output.get("text") or "")
    low, high = 0, len(text)
    best = ""
    while low <= high:
        middle = (low + high) // 2
        output["text"] = text[:middle]
        if encoded_size(output) <= MAX_BROKER_RESULT_BYTES:
            best = text[:middle]
            low = middle + 1
        else:
            high = middle - 1
    output["text"] = best
    if encoded_size(output) > MAX_BROKER_RESULT_BYTES:
        raise NetworkGatewayError("HTTP response metadata exceeds the IPC broker frame limit")
    return output


class NetworkGateway:
    """Read-only, no-ambient-credential HTTP gateway running in the trusted host."""

    @staticmethod
    def _default_socket_connector(sockaddr, *, timeout: float, family: int):
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            sock.settimeout(timeout)
            sock.connect(sockaddr)
            return sock
        except Exception:
            sock.close()
            raise

    def __init__(self, site_config_path: str | Path,
                 resolver: Callable = socket.getaddrinfo,
                 socket_connector: Callable | None = None,
                 ca_bundle_path: str | Path | None = None):
        self.site_config_path = Path(site_config_path)
        self._resolver = resolver
        self._socket_connector = socket_connector or self._default_socket_connector
        # The trusted host service uses the sandbox's already-shipped Certifi bundle
        # as an additional CA source. The worker cannot modify this host-side file
        # from its AppContainer. Windows system roots remain enabled as well.
        self.ca_bundle_path = (
            Path(ca_bundle_path) if ca_bundle_path is not None else
            Path(__file__).resolve().parent / "libs" / "certifi" / "cacert.pem"
        )
        self._ssl_context: ssl.SSLContext | None = None
        self._ssl_context_lock = threading.Lock()

    def _get_ssl_context(self) -> ssl.SSLContext:
        """Create a verified TLS context using OS roots plus the bundled Certifi roots.

        Certificate verification and hostname checking are mandatory. There is no
        insecure fallback when the CA bundle is missing or invalid.
        """
        if self._ssl_context is not None:
            return self._ssl_context
        with self._ssl_context_lock:
            if self._ssl_context is not None:
                return self._ssl_context
            path = self.ca_bundle_path
            try:
                info = path.lstat()
            except OSError as exc:
                raise NetworkGatewayError(
                    "HTTPS trust bundle is unavailable; expected sandbox/libs/certifi/cacert.pem"
                ) from exc
            if path.is_symlink() or not stat.S_ISREG(info.st_mode):
                raise NetworkGatewayError("HTTPS trust bundle must be a regular non-symlink file")
            if not MIN_CA_BUNDLE_BYTES <= info.st_size <= MAX_CA_BUNDLE_BYTES:
                raise NetworkGatewayError("HTTPS trust bundle size is outside the accepted range")
            try:
                context = ssl.create_default_context(purpose=ssl.Purpose.SERVER_AUTH)
                # Add the pinned project dependency's public roots in addition to
                # Windows' normal certificate stores. This fixes portable-runtime
                # deployments whose OpenSSL defaults do not contain public roots.
                context.load_verify_locations(cafile=str(path))
            except (OSError, ssl.SSLError) as exc:
                raise NetworkGatewayError(
                    f"HTTPS trust bundle could not be loaded: {type(exc).__name__}"
                ) from exc
            if context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname:
                raise NetworkGatewayError("HTTPS verification policy is not secure; request refused")
            self._ssl_context = context
            return context

    def _read_site_config(self) -> dict[str, Any]:
        return _safe_regular_config(self.site_config_path)

    def site(self) -> dict[str, str]:
        data = self._read_site_config()
        # Do not include or return api_key or any other credential field.
        raw_url = str(data.get("url") or "").strip()
        try:
            parsed, host, _port, _target = _parse_url(raw_url)
        except NetworkPolicyError as exc:
            raise NetworkGatewayError("site(): configured handler URL is invalid") from exc
        if parsed.scheme.lower() != "https":
            raise NetworkPolicyError("site(): configured site must use HTTPS")
        display_host = f"[{host}]" if ":" in host else host
        return {"site": f"https://{display_host}"}

    def _php_handler_settings(self) -> tuple[str, str, str]:
        """Return the fixed HTTPS handler URL, canonical host and secret from host config."""
        config = self._read_site_config()
        if config.get("php_gateway_enabled") is not True:
            raise NetworkPolicyError(
                "PHP gateway is disabled until the remote handler.php source has passed the server-side security review"
            )
        api_key = str(config.get("api_key") or "").strip()
        domain = _domain_from_handler_key(api_key)
        expected_url = f"https://{domain}/handler.php"
        configured_url = str(config.get("url") or "").strip()
        if configured_url != expected_url:
            raise NetworkPolicyError("PHP handler URL does not match the domain embedded in the saved key")
        configured_domain = config.get("domain")
        if configured_domain not in (None, "", domain):
            raise NetworkPolicyError("PHP handler domain does not match the saved key")
        parsed, host, port, target = _parse_url(configured_url)
        try:
            key_host = domain.encode("idna").decode("ascii").casefold()
        except UnicodeError as exc:
            raise NetworkPolicyError("PHP handler key domain is invalid") from exc
        if (parsed.scheme.lower() != "https" or host.casefold() != key_host
                or port != 443 or target != "/handler.php"):
            raise NetworkPolicyError("PHP handler must be the fixed HTTPS /handler.php endpoint")
        return configured_url, host, api_key

    def php(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST a bounded PHP wrapper to the configured handler without following redirects.

        The API key is read only by this trusted host-side gateway and added to the
        fixed X-Api-Key header. It is never accepted from IPC and never returned.
        """
        if not isinstance(payload, dict) or set(payload) != {"filename", "code", "run", "timeout"}:
            raise NetworkPolicyError("php(): invalid broker request envelope")
        filename = _validate_php_filename(payload.get("filename"))
        code = _validate_php_wrapper(filename, payload.get("code"))
        run = payload.get("run")
        if type(run) is not bool:
            raise NetworkPolicyError("php(): run must be a boolean")
        timeout_value = payload.get("timeout")
        if type(timeout_value) is not int or not 1 <= timeout_value <= MAX_PHP_TIMEOUT_SECONDS:
            raise NetworkPolicyError(f"php(): timeout must be from 1 to {MAX_PHP_TIMEOUT_SECONDS} seconds")

        handler_url, host, api_key = self._php_handler_settings()
        parsed, _normalized_host, port, target = _parse_url(handler_url)
        addresses = resolve_public_addresses(host, port, self._resolver)

        form_fields = {"filename": filename, "code": code}
        if run:
            form_fields["run"] = "1"
        try:
            body = urllib.parse.urlencode(form_fields).encode("utf-8")
        except Exception as exc:
            raise NetworkPolicyError("php(): request form could not be encoded") from exc
        if len(body) > MAX_PHP_FORM_BYTES:
            raise NetworkPolicyError("php(): encoded request exceeds 1 MiB")

        started = time.monotonic()
        connect_error: Exception | None = None
        sock = None
        sent_request = False
        request_started = False
        for family, ip in addresses:
            try:
                sockaddr = (ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port)
                sock = self._socket_connector(sockaddr, timeout=float(timeout_value), family=family)
                sock.settimeout(float(timeout_value))
                context = self._get_ssl_context()
                sock = context.wrap_socket(sock, server_hostname=host)
                sock.settimeout(float(timeout_value))
                display_host = f"[{host}]" if ":" in host else host
                headers = [
                    f"Host: {display_host}",
                    "Connection: close",
                    "Accept: application/json, text/plain, */*",
                    "Accept-Encoding: identity",
                    "User-Agent: DeepSeekChat-PHP-Broker/1.0",
                    "Content-Type: application/x-www-form-urlencoded; charset=utf-8",
                    f"Content-Length: {len(body)}",
                    f"X-Api-Key: {api_key}",
                ]
                request = (
                    f"POST {target} HTTP/1.1\r\n" + "\r\n".join(headers) + "\r\n\r\n"
                ).encode("ascii") + body
                if len(request) > MAX_PHP_FORM_BYTES + 4096:
                    raise NetworkPolicyError("php(): serialized request exceeds limit")
                request_started = True
                sock.sendall(request)
                sent_request = True
                break
            except (NetworkPolicyError, NetworkGatewayError):
                if sock is not None:
                    try: sock.close()
                    except Exception: pass
                raise
            except Exception as exc:
                connect_error = exc
                if sock is not None:
                    try: sock.close()
                    except Exception: pass
                sock = None
                # Never retry after sendall was entered: a partial/ambiguous POST could
                # have reached the handler and repeating it could execute PHP twice.
                if request_started:
                    break
                continue

        if sock is None or not sent_request:
            if isinstance(connect_error, ssl.SSLCertVerificationError):
                verify_code = getattr(connect_error, "verify_code", None)
                verify_message = " ".join(str(getattr(connect_error, "verify_message", "certificate rejected")).split())[:180]
                raise NetworkGatewayError(
                    f"PHP handler TLS verification failed (verify_code={verify_code}, verify_message={verify_message})"
                ) from connect_error
            raise NetworkGatewayError(
                f"PHP handler connection failed: {type(connect_error).__name__ if connect_error else 'connection error'}"
            ) from connect_error

        try:
            response = http.client.HTTPResponse(sock, method="POST")
            response.begin()
            status = int(response.status)
            response_headers: dict[str, str] = {}
            for name, value in response.getheaders()[:MAX_HEADER_COUNT]:
                key = str(name).casefold()
                if key in SAFE_RESPONSE_HEADERS and key not in response_headers:
                    response_headers[key] = str(value)[:2048]
            # Deliberately do not read or follow Location. The handler API key is bound
            # to the configured origin and must never be forwarded to a redirect target.
            raw = response.read(MAX_PHP_RESPONSE_BYTES + 1)
            truncated = len(raw) > MAX_PHP_RESPONSE_BYTES
            if truncated:
                raw = raw[:MAX_PHP_RESPONSE_BYTES]
            text = raw.decode("utf-8", errors="replace")
            # Defense in depth: even if a handler mistakenly reflects its auth header,
            # redact the exact key before parsing or returning any response content.
            text = text.replace(api_key, "[REDACTED]")
            result: dict[str, Any] = {
                "status": status,
                "ok": 200 <= status < 300,
                "text": text,
                "seconds": round(time.monotonic() - started, 3),
                "headers": response_headers,
                "truncated": truncated,
                "final_url": handler_url,
                "redirects": 0,
            }
            if not truncated and text:
                try:
                    result["json"] = json.loads(
                        text,
                        object_pairs_hook=_reject_duplicate_json_keys,
                        parse_constant=lambda item: (_ for _ in ()).throw(ValueError("invalid JSON constant")),
                    )
                except Exception:
                    pass
            response.close()
            return _fit_result_for_ipc(result)
        except (NetworkPolicyError, NetworkGatewayError):
            raise
        except ssl.SSLCertVerificationError as exc:
            verify_code = getattr(exc, "verify_code", None)
            verify_message = " ".join(str(getattr(exc, "verify_message", "certificate rejected")).split())[:180]
            raise NetworkGatewayError(
                f"PHP handler TLS verification failed (verify_code={verify_code}, verify_message={verify_message})"
            ) from exc
        except Exception as exc:
            raise NetworkGatewayError(f"PHP handler request failed: {type(exc).__name__}") from exc
        finally:
            try:
                sock.close()
            except Exception:
                pass

    def _site_files_handler_settings(self) -> tuple[str, str, str]:
        """Read the handler bearer key only in the trusted host process."""
        config = self._read_site_config()
        api_key = str(config.get("api_key") or "").strip()
        domain = _domain_from_handler_key(api_key)
        expected_url = f"https://{domain}/handler.php"
        configured_url = str(config.get("url") or "").strip()
        if configured_url != expected_url:
            raise NetworkPolicyError("Site Files handler URL does not match the saved API key domain")
        configured_domain = config.get("domain")
        if configured_domain not in (None, "", domain):
            raise NetworkPolicyError("Site Files handler domain does not match the saved API key")
        parsed, host, port, target = _parse_url(configured_url)
        if parsed.scheme.lower() != "https" or host.casefold() != domain.casefold() or port != 443 or target != "/handler.php":
            raise NetworkPolicyError("Site Files API must use the fixed HTTPS /handler.php endpoint")
        return configured_url, host, api_key

    def fs(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Perform a bounded, authenticated file operation in the configured web root."""
        clean = _validate_site_files_payload(payload)
        handler_url, host, api_key = self._site_files_handler_settings()
        _parsed, _host, port, target = _parse_url(handler_url)
        addresses = resolve_public_addresses(host, port, self._resolver)
        form = {
            "dch_action": "site_files_v1",
            "payload": json.dumps(clean, ensure_ascii=False, separators=(",", ":")),
        }
        try:
            body = urllib.parse.urlencode(form).encode("utf-8")
        except Exception as exc:
            raise NetworkPolicyError("files: request form could not be encoded") from exc
        if len(body) > 2 * 1024 * 1024:
            raise NetworkPolicyError("files: encoded request exceeds 2 MiB")

        timeout_value = MAX_FS_TIMEOUT_SECONDS
        started = time.monotonic()
        connect_error: Exception | None = None
        sock = None
        sent = False
        request_started = False
        for family, ip in addresses:
            try:
                sockaddr = (ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port)
                sock = self._socket_connector(sockaddr, timeout=float(timeout_value), family=family)
                sock.settimeout(float(timeout_value))
                sock = self._get_ssl_context().wrap_socket(sock, server_hostname=host)
                sock.settimeout(float(timeout_value))
                display_host = f"[{host}]" if ":" in host else host
                headers = [
                    f"Host: {display_host}", "Connection: close",
                    "Accept: application/json", "Accept-Encoding: identity",
                    "User-Agent: DeepSeekChat-SiteFiles/1.0",
                    "Content-Type: application/x-www-form-urlencoded; charset=utf-8",
                    f"Content-Length: {len(body)}", f"X-Api-Key: {api_key}",
                ]
                request = (f"POST {target} HTTP/1.1\r\n" + "\r\n".join(headers) + "\r\n\r\n").encode("ascii") + body
                if len(request) > 2 * 1024 * 1024 + 4096:
                    raise NetworkPolicyError("files: serialized request exceeds limit")
                request_started = True
                sock.sendall(request)
                sent = True
                break
            except (NetworkPolicyError, NetworkGatewayError):
                if sock is not None:
                    try: sock.close()
                    except Exception: pass
                raise
            except Exception as exc:
                connect_error = exc
                if sock is not None:
                    try: sock.close()
                    except Exception: pass
                sock = None
                if request_started:
                    break

        if sock is None or not sent:
            if isinstance(connect_error, ssl.SSLCertVerificationError):
                raise NetworkGatewayError("Site Files handler TLS certificate verification failed") from connect_error
            raise NetworkGatewayError(
                f"Site Files handler connection failed: {type(connect_error).__name__ if connect_error else 'connection error'}"
            ) from connect_error

        try:
            response = http.client.HTTPResponse(sock, method="POST")
            response.begin()
            status = int(response.status)
            response_headers: dict[str, str] = {}
            for name, value in response.getheaders()[:MAX_HEADER_COUNT]:
                key = str(name).casefold()
                if key in SAFE_RESPONSE_HEADERS and key not in response_headers:
                    response_headers[key] = str(value)[:2048]
            raw = response.read(MAX_FS_RESPONSE_BYTES + 1)
            truncated = len(raw) > MAX_FS_RESPONSE_BYTES
            raw = raw[:MAX_FS_RESPONSE_BYTES] if truncated else raw
            text = raw.decode("utf-8", errors="replace").replace(api_key, "[REDACTED]")
            result: dict[str, Any] = {
                "status": status, "ok": 200 <= status < 300,
                "text": text, "seconds": round(time.monotonic() - started, 3),
                "headers": response_headers, "truncated": truncated,
                "final_url": handler_url, "redirects": 0,
            }
            if not truncated and text:
                try:
                    result["json"] = json.loads(
                        text, object_pairs_hook=_reject_duplicate_json_keys,
                        parse_constant=lambda item: (_ for _ in ()).throw(ValueError("invalid JSON constant")),
                    )
                    # Avoid duplicating a large Base64 file-read response in both
                    # `text` and `json`; the parsed object must survive IPC framing.
                    result["text"] = ""
                except Exception:
                    pass
            response.close()
            marker = result.get("json")
            if not isinstance(marker, dict) or marker.get("site_files_api") != 1:
                raise NetworkGatewayError(
                    "Remote handler does not expose Site Files API v1. Deploy the updated handler.php and handler_security.php first."
                )
            return _fit_result_for_ipc(result)
        except (NetworkPolicyError, NetworkGatewayError):
            raise
        except Exception as exc:
            raise NetworkGatewayError(f"Site Files handler request failed: {type(exc).__name__}") from exc
        finally:
            try: sock.close()
            except Exception: pass

    def _one_request(self, url: str, method: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
        parsed, host, port, target = _parse_url(url)
        addresses = resolve_public_addresses(host, port, self._resolver)
        last_error: Exception | None = None
        for family, ip in addresses:
            sock = None
            try:
                sockaddr = (ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port)
                sock = self._socket_connector(sockaddr, timeout=timeout, family=family)
                sock.settimeout(timeout)
                if parsed.scheme.lower() == "https":
                    context = self._get_ssl_context()
                    sock = context.wrap_socket(sock, server_hostname=host)
                    sock.settimeout(timeout)
                display_host = f"[{host}]" if ":" in host else host
                request_headers = {
                    "host": display_host,
                    "connection": "close",
                    "accept-encoding": "identity",
                    "user-agent": "DeepSeekChat-Sandbox/1.0",
                }
                request_headers.update(headers)
                lines = [f"{method} {target} HTTP/1.1"]
                for name, value in request_headers.items():
                    # Only fixed host/transport fields and the small explicit allow-list
                    # reach this point. Header values have already been CR/LF checked.
                    lines.append(f"{name}: {value}")
                raw_request = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1", "strict")
                if len(raw_request) > MAX_HEADER_BYTES + MAX_URL_LENGTH + 2048:
                    raise NetworkPolicyError("http(): serialized request exceeds limit")
                sock.sendall(raw_request)
                response = http.client.HTTPResponse(sock, method=method)
                response.begin()
                status = int(response.status)
                response_headers = {}
                for name, value in response.getheaders()[:MAX_HEADER_COUNT]:
                    key = str(name).casefold()
                    if key in SAFE_RESPONSE_HEADERS and key not in response_headers:
                        response_headers[key] = str(value)[:2048]
                location = response.getheader("Location")
                raw = b"" if method == "HEAD" else response.read(MAX_RESPONSE_BYTES + 1)
                truncated = len(raw) > MAX_RESPONSE_BYTES
                if truncated:
                    raw = raw[:MAX_RESPONSE_BYTES]
                text = raw.decode("utf-8", errors="replace")
                result: dict[str, Any] = {
                    "status": status,
                    "ok": 200 <= status < 300,
                    "text": text,
                    "seconds": 0.0,
                    "headers": response_headers,
                    "truncated": truncated,
                    "final_url": url,
                }
                if not truncated and text:
                    try:
                        result["json"] = json.loads(
                            text,
                            parse_constant=lambda value: (_ for _ in ()).throw(
                                ValueError(f"non-standard JSON constant: {value}")
                            ),
                        )
                    except Exception:
                        # Invalid/non-standard upstream JSON remains available as text,
                        # but never poisons the strict IPC response envelope.
                        pass
                response.close()
                return {"result": result, "location": location}
            except (NetworkPolicyError, NetworkGatewayError):
                raise
            except Exception as exc:
                last_error = exc
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass
        if last_error is not None:
            if isinstance(last_error, ssl.SSLCertVerificationError):
                verify_code = getattr(last_error, "verify_code", None)
                verify_message = str(getattr(last_error, "verify_message", "certificate rejected"))
                verify_message = " ".join(verify_message.split())[:240]
                raise NetworkGatewayError(
                    f"TLS certificate verification failed (verify_code={verify_code}, "
                    f"verify_message={verify_message})"
                ) from last_error
            if isinstance(last_error, ssl.SSLError):
                reason = str(getattr(last_error, "reason", "TLS negotiation failed"))
                reason = " ".join(reason.split())[:160]
                raise NetworkGatewayError(f"TLS negotiation failed: {reason}") from last_error
            raise NetworkGatewayError(f"HTTP connection failed: {type(last_error).__name__}") from last_error
        raise NetworkGatewayError("HTTP connection failed")

    def http(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict) or set(payload) != {
            "url", "method", "data", "data_encoding", "headers", "timeout"
        }:
            raise NetworkPolicyError("http(): invalid gateway request envelope")
        method = str(payload.get("method") or "").upper()
        if method not in ALLOWED_METHODS:
            raise NetworkPolicyError("http(): Stage 12F2-C permits GET and HEAD only; request bodies are disabled")
        if payload.get("data") is not None:
            raise NetworkPolicyError("http(): request bodies are disabled in read-only gateway")
        data_encoding = payload.get("data_encoding")
        if not isinstance(data_encoding, str) or data_encoding not in {"text", "base64"}:
            raise NetworkPolicyError("http(): invalid data encoding")
        headers = _validate_headers(payload.get("headers"))
        try:
            timeout = float(payload.get("timeout", 15))
        except (TypeError, ValueError):
            raise NetworkPolicyError("http(): invalid timeout")
        if not 1 <= timeout <= 20:
            raise NetworkPolicyError("http(): timeout must be from 1 to 20 seconds")

        original = str(payload.get("url") or "")
        _initial_parsed, _initial_host, _initial_port, _initial_target = _parse_url(original)
        current = original
        start = time.monotonic()
        initial_scheme = _initial_parsed.scheme.lower()
        redirects = 0
        while True:
            # Validate before every DNS resolution and every connection.
            _parse_url(current)
            fetched = self._one_request(current, method, headers, timeout)
            result = fetched["result"]
            location = fetched["location"]
            if result["status"] not in {301, 302, 303, 307, 308} or not location:
                result["seconds"] = round(time.monotonic() - start, 3)
                result["redirects"] = redirects
                return _fit_result_for_ipc(result)
            if redirects >= MAX_REDIRECTS:
                raise NetworkPolicyError("http(): redirect limit exceeded")
            next_url = urllib.parse.urljoin(current, str(location))
            next_parsed, _host, _port, _target = _parse_url(next_url)
            if initial_scheme == "https" and next_parsed.scheme.lower() != "https":
                raise NetworkPolicyError("http(): HTTPS downgrade redirect is blocked")
            current = next_url
            redirects += 1

    def dispatch(self, operation: str, payload: dict, context: dict) -> dict:
        if operation == "ping":
            enabled = ["ping", "site", "http", "fs"]
            try:
                if self._read_site_config().get("php_gateway_enabled") is True:
                    enabled.append("php")
            except Exception:
                # Ping identity remains available even when the site config is absent
                # or malformed; php simply stays unadvertised and fail-closed.
                pass
            return {
                "authenticated": True,
                "protocol_version": 1,
                "task_id": context["task_id"],
                "client_pid": context["client_pid"],
                "appcontainer_sid": context["appcontainer_sid"],
                "enabled_operations": enabled,
            }
        if operation == "site":
            if payload:
                raise NetworkPolicyError("site(): payload must be empty")
            return self.site()
        if operation == "http":
            return self.http(payload)
        if operation == "php":
            return self.php(payload)
        if operation == "fs":
            return self.fs(payload)
        raise NetworkPolicyError(f"Operation {operation!r} is not enabled in Stage 12F2-D")
