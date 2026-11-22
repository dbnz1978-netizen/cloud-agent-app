"""sbx — помощник для кода ИИ внутри песочницы.

В legacy-режиме адрес и ключ читаются из sbx_config.json. В AppContainer-режиме
конфигурация недоступна: разрешённые операции идут через DEEPSEEKCHAT_BROKER_PIPE,
а ключ остаётся только в доверенном родительском процессе.

    import sbx
    r = sbx.php("Translate.php", PHP_CODE)         # сохранить PHP в корне сайта (без запуска)
    r = sbx.files.list("")                         # список файлов/папок сайта
    r = sbx.http("https://site.ru/page/")            # обычный GET/POST (без ключа)
    sbx.screenshot("https://site.ru/page/", "after.png", full_page=True)
    base = sbx.site()                                # "https://site.ru" — адрес сайта проекта

Только стандартная библиотека (selenium нужен лишь для screenshot).
"""
import base64, json, os, pathlib, time, urllib.parse, urllib.request, urllib.error

try:
    from sbx_ipc import BrokerError as _BrokerError, broker_enabled as _broker_enabled, request as _broker_request
except Exception:  # legacy standalone folders may not yet contain the IPC helper
    _BrokerError = RuntimeError
    def _broker_enabled():
        return False
    def _broker_request(operation, payload=None, timeout_ms=10_000):
        raise RuntimeError("IPC broker helper is unavailable.")

BASE = pathlib.Path(os.environ.get("SANDBOX_DIR") or pathlib.Path(__file__).resolve().parent)
_CONFIG_NAME = "sbx_config.json"
MAX_TEXT = 5_000_000        # жёсткий предел чтения тела ответа в байтах для sbx.php/http


def _appcontainer_mode():
    return str(os.environ.get("DEEPSEEKCHAT_APPCONTAINER") or "").strip() == "1"


def _require_broker(operation):
    if _appcontainer_mode() and not _broker_enabled():
        raise SbxError(
            f"{operation}() отключён в изолированном AppContainer: прямой доступ к сети и "
            "ключам запрещён. Защищённый IPC-брокер ещё не подключён."
        )


class SbxError(Exception):
    pass


class SbxFileNotFoundError(SbxError):
    """A requested site file/path is absent; this is distinct from access failures."""

    error_code = "file_not_found"

    def __init__(self, path: str, message: str = "Site file was not found.") -> None:
        super().__init__(message)
        self.path = path


def _config():
    if _appcontainer_mode() or _broker_enabled():
        raise SbxError("В режиме AppContainer конфигурация и ключ доступны только доверенному IPC-брокеру.")
    # DeepSeekChat supplies an ephemeral config for the originating chat/job.
    # When present it is authoritative: a broken custom profile must never fall
    # back silently to the global server key.
    override = str(os.environ.get("DEEPSEEKCHAT_HANDLER_CONFIG") or "").strip()
    path = pathlib.Path(override) if override else BASE / _CONFIG_NAME
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if override:
            raise SbxError("Не найдена временная конфигурация обработчика текущей сессии.")
        raise SbxError("Нет sbx_config.json: запустите парсер, он создаст его при старте.")
    except Exception as exc:
        raise SbxError(f"Конфигурация обработчика не читается: {exc}")
    if cfg.get("error"):
        raise SbxError(str(cfg.get("error")))
    if not cfg.get("api_key") or not cfg.get("url"):
        raise SbxError("В sbx_config.json нет api_key или url.")
    endpoint = urllib.parse.urlsplit(str(cfg["url"]))
    if endpoint.scheme.lower() not in {"http", "https"} or not endpoint.hostname or endpoint.username or endpoint.password:
        raise SbxError("В sbx_config.json url должен быть HTTP/HTTPS URL без логина и пароля.")
    return cfg


def _host(url):
    return (urllib.parse.urlsplit(url).hostname or "").lower()


def _clip(text):
    if len(text) > MAX_TEXT:
        return text[:MAX_TEXT] + f"\n...[обрезано, всего {len(text)} символов]"
    return text


def _do(req, timeout):
    t0 = time.monotonic()
    body_truncated = False
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw, status, headers = resp.read(MAX_TEXT + 1), resp.status, dict(resp.headers)
    except urllib.error.HTTPError as exc:       # 4xx/5xx — тоже результат, не исключение
        try:
            raw, status, headers = exc.read(MAX_TEXT + 1), exc.code, dict(exc.headers)
        finally:
            exc.close()
    except Exception as exc:
        raise SbxError(f"запрос не удался: {type(exc).__name__}: {exc}") from exc
    if len(raw) > MAX_TEXT:
        raw = raw[:MAX_TEXT]
        body_truncated = True
    text = raw.decode("utf-8", errors="replace")
    if body_truncated:
        text += f"\n...[ответ ограничен первыми {MAX_TEXT} байтами]..."
    out = {"status": status, "ok": 200 <= status < 300, "text": _clip(text),
           "seconds": round(time.monotonic() - t0, 2), "headers": headers,
           "truncated": body_truncated}
    try:
        # Do not parse an intentionally truncated JSON fragment as a valid JSON response.
        if not body_truncated:
            out["json"] = json.loads(text)
    except Exception:
        pass
    return out


def _wrap_php(filename, code):
    """handler.php принимает PHP-скрипт с константами FILE_PATH и FILE_CONTENT (nowdoc).
    Собираем его здесь, чтобы ИИ присылал просто содержимое PHP-файла."""
    if not isinstance(filename, str) or not filename or filename.startswith(("/", "\\")) \
            or any(part in {"", ".", ".."} for part in filename.replace("\\", "/").split("/")) \
            or any(c in filename for c in "'\"\\") or any(ord(c) < 32 or ord(c) == 127 for c in filename):
        raise SbxError("filename: относительный путь без пустых сегментов, «.»/«..», управляющих символов и кавычек")
    code = code.replace("\r\n", "\n")
    if code.startswith("\ufeff"):
        code = code[1:]
    while True:
        label = "EOT_" + os.urandom(4).hex()
        if label not in code:
            break
    return f"<?php\nconst FILE_PATH = '{filename}';\nconst FILE_CONTENT = <<<'{label}'\n{code}\n{label};\n"


def site():
    """Адрес сайта проекта без завершающего «/», например "https://site.ru". Ключ не раскрывает."""
    _require_broker("site")
    if _broker_enabled():
        try:
            value = _broker_request("site", {})
            return str(value.get("site") or "").rstrip("/")
        except _BrokerError as exc:
            raise SbxError(str(exc)) from exc
    cfg = _config()
    domain = cfg.get("domain") or urllib.parse.urlsplit(cfg["url"]).netloc
    scheme = urllib.parse.urlsplit(cfg["url"]).scheme or "https"
    return f"{scheme}://{domain}".rstrip("/")



class _SiteFiles:
    """Authenticated website-root file API using the handler assigned to this job.

    In AppContainer broker mode the key remains in the trusted host process. In
    full_access mode sbx reads the ephemeral per-chat config selected by DeepSeekChat.
    """
    def _call(self, payload):
        _require_broker("files")
        if _broker_enabled():
            try:
                return _broker_request("fs", payload, timeout_ms=30_000)
            except _BrokerError as exc:
                raise SbxError(str(exc)) from exc
        cfg = _config()
        form = {"dch_action": "site_files_v1",
                "payload": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))}
        req = urllib.request.Request(
            cfg["url"], data=urllib.parse.urlencode(form).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
                     "X-Api-Key": cfg["api_key"]})
        return _do(req, 30)

    @staticmethod
    def _path(path, allow_root=False):
        if not isinstance(path, str) or len(path) > 1024:
            raise SbxError("Website path must be a string of at most 1024 characters.")
        if allow_root and path in {"", "."}:
            return ""
        if not path or path.startswith(("/", "\\")) or "\\" in path or ":" in path:
            raise SbxError("Only relative website paths are allowed.")
        if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in path):
            raise SbxError("Website path contains control characters.")
        parts = path.split("/")
        if any(part in {"", ".", ".."} for part in parts):
            raise SbxError("Website path must not contain empty, dot or parent segments.")
        folded = [part.casefold() for part in parts]
        if folded[0] == "_sandbox":
            raise SbxError("Internal execution directory is protected from ordinary file operations.")
        protected = {
            "handler.php", "handler_security.php", "provision_handler_key.php",
            "api_key.php", "api.key", "api_key", "apikey", "secret.php",
            "secrets.php", "credentials.php", "database_credentials.php",
            "db_credentials.php", "database.php", "db.php", "mysql.php",
            "config.php", "wp-config.php", "authorized_keys", "known_hosts",
        }
        secret_dirs = {".ssh", ".gnupg", ".aws", ".azure", ".kube", ".deepseekchat-handler"}
        import re
        for part in folded:
            if (part in protected or part in secret_dirs or part == ".env" or part.startswith(".env.")
                    or part.endswith((".pem", ".key", ".p12", ".pfx", ".keystore"))
                    or part.startswith(("id_rsa", "id_ed25519"))
                    or re.search(r"(^|[._-])(secret|secrets|credential|credentials|password|passwords|passwd|token|tokens|access[-_]?token|refresh[-_]?token|api[-_]?key|client[-_]?secret|auth)([._-]|$)", part)):
                raise SbxError("Credential, key and handler-control files are protected.")
        return path

    def ping(self):
        return self._call({"op": "ping"})

    def list(self, path="", limit=200):
        return self._call({"op": "list", "path": self._path(path, allow_root=True), "limit": int(limit)})

    def stat(self, path):
        return self._call({"op": "stat", "path": self._path(path)})

    def read_bytes(self, path, offset=0, limit=96 * 1024):
        result = self._call({"op": "read", "path": self._path(path),
                             "offset": int(offset), "limit": int(limit)})
        if result.get("ok") and isinstance(result.get("json"), dict):
            fs_data = result["json"].get("fs")
            if isinstance(fs_data, dict) and isinstance(fs_data.get("content_base64"), str):
                try:
                    result["content"] = base64.b64decode(fs_data["content_base64"], validate=True)
                except Exception as exc:
                    raise SbxError("Site Files API returned invalid Base64 file content.") from exc
        return result

    def read_text(self, path, offset=0, limit=96 * 1024, encoding="utf-8", errors="strict"):
        result = self.read_bytes(path, offset=offset, limit=limit)
        if result.get("ok") and isinstance(result.get("content"), bytes):
            try:
                result["content"] = result["content"].decode(encoding, errors=errors)
            except Exception as exc:
                raise SbxError(f"Cannot decode {path!r} as {encoding}: {exc}") from exc
        return result

    def write(self, path, content, create_parents=True):
        if isinstance(content, str):
            raw = content.encode("utf-8")
        elif isinstance(content, (bytes, bytearray, memoryview)):
            raw = bytes(content)
        else:
            raise SbxError("files.write content must be str or bytes-like.")
        if len(raw) > 96 * 1024:
            raise SbxError("files.write is limited to 96 KiB per request; split larger files into chunks.")
        return self._call({"op": "write", "path": self._path(path),
                           "content_base64": base64.b64encode(raw).decode("ascii"),
                           "create_parents": bool(create_parents)})

    def delete(self, path):
        return self._call({"op": "delete", "path": self._path(path)})

    def mkdir(self, path, parents=True):
        return self._call({"op": "mkdir", "path": self._path(path), "parents": bool(parents)})

    def rmdir(self, path):
        return self._call({"op": "rmdir", "path": self._path(path)})

    def copy(self, path, destination, create_parents=True):
        return self._call({"op": "copy", "path": self._path(path),
                           "destination": self._path(destination),
                           "create_parents": bool(create_parents)})

    def move(self, path, destination, create_parents=True):
        return self._call({"op": "move", "path": self._path(path),
                           "destination": self._path(destination),
                           "create_parents": bool(create_parents)})




class _SiteFilesV2:
    """Additive API-v2 helpers; legacy sbx.files keeps its old method signatures."""
    def __init__(self, legacy):
        self._legacy = legacy

    def _call(self, payload):
        return self._legacy._call(payload)

    @staticmethod
    def _data(response):
        if not isinstance(response, dict):
            raise SbxError("Site Files API returned a non-object response.")
        body = response.get("json")
        if not isinstance(body, dict) and isinstance(response.get("text"), str):
            try: body = json.loads(response["text"])
            except Exception: body = None
        if not isinstance(body, dict):
            raise SbxError(response.get("text") or "Site Files API returned an unreadable response.")
        if not response.get("ok", False) or not body.get("ok", False):
            message = str(body.get("message") or response.get("text") or "Site Files API request failed.")
            if body.get("error_code") == "file_not_found":
                raise SbxFileNotFoundError(str(body.get("path") or ""), message)
            raise SbxError(message)
        fs = body.get("fs")
        if not isinstance(fs, dict):
            raise SbxError("Site Files API response does not contain fs data.")
        return fs

    def capabilities(self):
        return self._data(self._call({"op":"capabilities"}))

    def list_all(self, path="", limit=1000):
        items, cursor = [], 0
        for _ in range(100000):
            page = self._data(self._call({"op":"list","path":self._legacy._path(path,True),"limit":int(limit),"cursor":cursor}))
            items.extend(page.get("items") or [])
            if not page.get("has_more"): return items
            nxt=page.get("next_cursor")
            if type(nxt) is not int or nxt<=cursor: raise SbxError("files.list returned an invalid next_cursor.")
            cursor=nxt
        raise SbxError("files.list_all exceeded its page ceiling.")

    def walk_all(self, path="", limit=500, max_depth=64, max_entries=500000, include_hidden=True):
        """Return a complete walk snapshot or raise instead of hiding truncation."""
        normalized = self._legacy._path(path, True)
        first = self._data(self._call({
            "op": "walk", "path": normalized, "limit": int(limit), "cursor": 0,
            "max_depth": int(max_depth), "max_entries": int(max_entries),
            "include_hidden": bool(include_hidden),
        }))
        items = list(first.get("items") or [])
        scan_id = first.get("scan_id")

        if first.get("scan_truncated") is True:
            # If the server created a snapshot, close it before reporting
            # that the returned inventory is incomplete.
            if scan_id:
                try:
                    self._call({"op": "walk_close", "scan_id": scan_id})
                except Exception:
                    pass
            raise SbxError(
                "files.walk result is incomplete: server truncated the inventory at max_entries. "
                "Split the scan into smaller subdirectories or raise the supported limit; "
                "do not treat this list as complete."
            )

        if not scan_id:
            if first.get("has_more") is True:
                raise SbxError(
                    "files.walk returned more pages but no scan_id; completeness cannot be guaranteed."
                )
            return items

        cursor = first.get("next_cursor")
        try:
            if first.get("has_more") is not True:
                return items
            if type(cursor) is not int or cursor <= 0:
                raise SbxError("files.walk returned an invalid first next_cursor.")

            while True:
                page = self._data(self._call({
                    "op": "walk", "path": normalized, "limit": int(limit), "cursor": cursor,
                    "scan_id": scan_id, "max_depth": int(max_depth),
                    "max_entries": int(max_entries), "include_hidden": bool(include_hidden),
                }))
                items.extend(page.get("items") or [])
                if page.get("scan_truncated") is True:
                    raise SbxError(
                        "files.walk result is incomplete: server truncated the inventory at max_entries. "
                        "Split the scan into smaller subdirectories; do not treat this list as complete."
                    )
                if page.get("has_more") is not True:
                    return items
                nxt = page.get("next_cursor")
                if type(nxt) is not int or nxt <= cursor:
                    raise SbxError("files.walk returned an invalid next_cursor.")
                cursor = nxt
        finally:
            try:
                self._call({"op": "walk_close", "scan_id": scan_id})
            except Exception:
                pass

    def stat(self, path):
        """Return path metadata or raise SbxFileNotFoundError when the path is absent."""
        return self._data(self._call({"op": "stat", "path": self._legacy._path(path)}))

    def exists(self, path):
        """Return False only for a confirmed file_not_found response; propagate other errors."""
        try:
            self.stat(path)
        except SbxFileNotFoundError:
            return False
        return True

    def hash(self, path):
        """Return size and SHA-256; missing paths raise SbxFileNotFoundError."""
        return self._data(self._call({"op": "hash", "path": self._legacy._path(path)}))

    @staticmethod
    def _save_resume_state(path, value):
        state_path = pathlib.Path(path)
        temporary = state_path.with_name(state_path.name + ".tmp")
        temporary.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        temporary.replace(state_path)

    @staticmethod
    def _load_resume_state(path):
        state_path = pathlib.Path(path)
        try:
            value = json.loads(state_path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else None
        except (OSError, ValueError, TypeError):
            return None

    def read_to_file(self, path, destination, chunk_size=1024*1024):
        """Download to a .part file and resume after interruption; verify final SHA-256."""
        import hashlib
        chunk_size=max(1,min(1024*1024,int(chunk_size)))
        target=pathlib.Path(destination)
        target.parent.mkdir(parents=True,exist_ok=True)
        remote_path=self._legacy._path(path)
        remote=self.hash(path)
        expected_size=int(remote.get("size",-1))
        expected_hash=str(remote.get("sha256") or "")
        if expected_size<0 or len(expected_hash)!=64:
            raise SbxError("Remote hash response did not include a valid size and SHA-256.")
        partial=target.with_name(target.name+".cloudagent-part")
        state_path=target.with_name(target.name+".cloudagent-download.json")
        state=self._load_resume_state(state_path)
        resume_ok=(state is not None and state.get("path")==remote_path
                   and state.get("size")==expected_size and state.get("sha256")==expected_hash
                   and partial.is_file() and partial.stat().st_size<=expected_size)
        if not resume_ok:
            partial.unlink(missing_ok=True)
            state={"path":remote_path,"size":expected_size,"sha256":expected_hash}
            self._save_resume_state(state_path,state)
        offset=partial.stat().st_size if partial.exists() else 0
        digest=hashlib.sha256()
        if offset:
            with partial.open("rb") as existing:
                for block in iter(lambda:existing.read(1024*1024),b""):
                    digest.update(block)
        try:
            with partial.open("ab" if offset else "wb") as out:
                while offset<expected_size:
                    response=self._call({"op":"read","path":remote_path,"offset":offset,"limit":chunk_size})
                    meta=self._data(response)
                    raw=base64.b64decode(meta.get("content_base64",""),validate=True)
                    if not raw:
                        if meta.get("eof") and offset==expected_size: break
                        raise SbxError("files.read made no progress before EOF.")
                    if offset+len(raw)>expected_size:
                        raise SbxError("Remote file grew during download; refusing to append beyond initial size.")
                    out.write(raw); out.flush()
                    digest.update(raw); offset+=len(raw)
                    self._save_resume_state(state_path,{"path":remote_path,"size":expected_size,
                        "sha256":expected_hash,"received_bytes":offset})
            if offset!=expected_size or digest.hexdigest()!=expected_hash:
                raise SbxError("Downloaded file size or SHA-256 does not match the remote snapshot.")
            # Confirm the source did not change while the transfer was in progress.
            current=self.hash(path)
            if current.get("sha256")!=expected_hash or int(current.get("size",-1))!=expected_size:
                raise SbxError("Remote file changed during download; partial file retained for diagnosis.")
            partial.replace(target)
            state_path.unlink(missing_ok=True)
            return {"path":str(target),"bytes":offset,"sha256":digest.hexdigest(),"resumed":bool(offset and state.get("received_bytes"))}
        except Exception as exc:
            raise SbxError(f"Download interrupted; verified partial data is retained at {partial}: {exc}") from exc

    def _backup_root(self):
        configured = str(os.environ.get("CLOUD_AGENT_BACKUP_DIR") or "").strip()
        root = pathlib.Path(configured).expanduser() if configured else BASE.parent / "backups"
        result = root / "site_files"
        result.mkdir(parents=True, exist_ok=True)
        return result

    def _backup_remote_file(self, path):
        from datetime import datetime, timezone
        remote_path = self._legacy._path(path)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + "-" + os.urandom(3).hex()
        relative = pathlib.PurePosixPath(remote_path)
        backup_path = self._backup_root() / stamp / pathlib.Path(*relative.parts)
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        backup_path = backup_path.with_name(backup_path.name + ".bak")
        downloaded = self.read_to_file(remote_path, backup_path)
        metadata = {
            "schema": "cloud-agent-site-file-backup/v1", "remote_path": remote_path,
            "backup_path": str(backup_path), "created_at": datetime.now(timezone.utc).isoformat(),
            "size_bytes": int(downloaded["bytes"]), "sha256": str(downloaded["sha256"]),
        }
        self._save_resume_state(pathlib.Path(str(backup_path) + ".json"), metadata)
        self._verify_backup_record(metadata)
        return metadata

    @staticmethod
    def _verify_backup_record(metadata):
        import hashlib
        if not isinstance(metadata, dict):
            raise SbxError("Overwrite resume state has no verified backup record.")
        backup_path = pathlib.Path(str(metadata.get("backup_path") or ""))
        if not backup_path.is_file():
            raise SbxError("The local pre-overwrite backup is missing; remote replacement was not resumed.")
        if backup_path.stat().st_size != int(metadata.get("size_bytes", -1)):
            raise SbxError("The local pre-overwrite backup size does not match its metadata.")
        digest = hashlib.sha256()
        with backup_path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        if digest.hexdigest() != str(metadata.get("sha256") or ""):
            raise SbxError("The local pre-overwrite backup SHA-256 does not match.")
        return backup_path

    def site_file_backups(self, limit=100):
        root = self._backup_root()
        results = []
        metadata_paths = list(root.rglob("*.bak.json"))
        metadata_paths.sort(key=lambda item: item.stat().st_mtime if item.exists() else 0, reverse=True)
        for metadata_path in metadata_paths:
            try:
                item = self._load_resume_state(metadata_path)
                if item is None:
                    continue
                try:
                    self._verify_backup_record(item)
                    item["verified"] = True
                except (OSError, SbxError, TypeError, ValueError):
                    item["verified"] = False
                results.append(item)
            except OSError:
                continue
            if len(results) >= max(1, int(limit)):
                break
        return results

    def restore_site_file_backup(self, backup_path, chunk_size=1024*1024):
        backup = pathlib.Path(backup_path).expanduser().resolve()
        metadata = self._load_resume_state(pathlib.Path(str(backup) + ".json"))
        if not metadata:
            raise SbxError("Backup metadata is unavailable; cannot determine the original site path.")
        self._verify_backup_record(metadata)
        return self.write_file(str(metadata.get("remote_path") or ""), backup, overwrite=True, chunk_size=chunk_size)

    def upload_status(self, upload_id):
        return self._data(self._call({"op":"upload_status","upload_id":str(upload_id)}))

    def upload_abort(self, upload_id):
        return self._data(self._call({"op":"upload_abort","upload_id":str(upload_id)}))

    def write_file(self, path, source, overwrite=False, upload_id=None, chunk_size=1024*1024):
        """Upload with resume/SHA-256; overwrite first creates a verified local backup."""
        import hashlib
        if type(overwrite) is not bool:
            raise SbxError("overwrite must be a boolean.")
        src=pathlib.Path(source)
        if not src.is_file(): raise SbxError(f"Upload source does not exist: {src}")
        total=src.stat().st_size
        chunk_size=max(1,min(1024*1024,int(chunk_size)))
        digest=hashlib.sha256()
        with src.open("rb") as stream:
            for block in iter(lambda:stream.read(1024*1024),b""): digest.update(block)
        sha=digest.hexdigest()
        remote_path=self._legacy._path(path)
        remote_tag=hashlib.sha256(remote_path.encode("utf-8")).hexdigest()[:12]
        state_path=src.with_name(src.name+".cloudagent-upload-"+remote_tag+".json")
        state=self._load_resume_state(state_path)
        if upload_id is None and state is not None:
            if (state.get("source")==str(src.resolve()) and state.get("path")==remote_path
                and state.get("total_bytes")==total and state.get("sha256")==sha
                and state.get("overwrite",False)==overwrite):
                upload_id=str(state.get("upload_id") or "") or None
            else:
                previous=str(state.get("upload_id") or "")
                if previous:
                    try: self.upload_abort(previous)
                    except Exception: pass
                state_path.unlink(missing_ok=True)
                state=None

        backup_info = None
        if upload_id:
            if overwrite:
                backup_info = (state or {}).get("backup")
                self._verify_backup_record(backup_info)
            remote_state=self.upload_status(upload_id)
            if (remote_state.get("path")!=remote_path or int(remote_state.get("total_bytes",-1))!=total
                or remote_state.get("sha256") not in ("",sha)):
                raise SbxError("Upload resume session does not match the source file.")
            offset=int(remote_state.get("received_bytes",0))
        else:
            expected=""
            if overwrite:
                backup_info = self._backup_remote_file(remote_path)
                expected = str(backup_info["sha256"])
            begin={"op":"upload_begin","path":remote_path,"total_bytes":total,"sha256":sha,
                   "create_parents":True,"overwrite":overwrite}
            if expected: begin["expected_target_sha256"]=expected
            created=self._data(self._call(begin))
            upload_id=str(created["upload_id"])
            offset=int(created.get("next_offset",0))
        state={"upload_id":upload_id,"source":str(src.resolve()),"path":remote_path,
               "total_bytes":total,"sha256":sha,"overwrite":overwrite,"backup":backup_info}
        self._save_resume_state(state_path,state)
        with src.open("rb") as stream:
            while offset<total:
                stream.seek(offset)
                chunk=stream.read(min(chunk_size,total-offset))
                if not chunk: raise SbxError("Upload source ended before the announced size.")
                sent=False
                for attempt in range(3):
                    try:
                        chunk_state=self._data(self._call({"op":"upload_chunk","upload_id":upload_id,
                            "offset":offset,"content_base64":base64.b64encode(chunk).decode("ascii")}))
                        next_offset=int(chunk_state.get("received_bytes",offset+len(chunk)))
                        if next_offset!=offset+len(chunk):
                            raise SbxError("Server acknowledged an unexpected upload offset.")
                        offset=next_offset
                        sent=True
                        break
                    except Exception as exc:
                        try:
                            remote_state=self.upload_status(upload_id)
                            remote_offset=int(remote_state.get("received_bytes",offset))
                        except Exception:
                            if attempt==2: raise SbxError(f"Upload interrupted; resume ID {upload_id} retained: {exc}") from exc
                            continue
                        if remote_offset==offset+len(chunk):
                            offset=remote_offset
                            sent=True
                            break
                        if remote_offset==offset:
                            if attempt==2:
                                raise SbxError(f"Upload interrupted; resume ID {upload_id} retained: {exc}") from exc
                            continue
                        if remote_offset<0 or remote_offset>total:
                            raise SbxError("Server returned an invalid upload offset.")
                        offset=remote_offset
                        sent=True
                        break
                if not sent:
                    raise SbxError(f"Upload interrupted; resume ID {upload_id} retained.")
                state["received_bytes"]=offset
                self._save_resume_state(state_path,state)
        result=self._data(self._call({"op":"upload_commit","upload_id":upload_id}))
        if int(result.get("bytes",-1))!=total or result.get("sha256")!=sha:
            raise SbxError("Committed file size or SHA-256 does not match the source; resume state retained.")
        state_path.unlink(missing_ok=True)
        if backup_info is not None:
            result["backup"] = backup_info
        return result

    def backup_list(self, limit=100, cursor=0):
        return self._data(self._call({"op":"backup_list","limit":int(limit),"cursor":int(cursor)}))

    def backup_restore(self, backup_id, destination, expected_target_sha256=None):
        payload={"op":"backup_restore","backup_id":str(backup_id),"destination":self._legacy._path(destination)}
        if expected_target_sha256: payload["expected_target_sha256"]=str(expected_target_sha256)
        return self._data(self._call(payload))

    def zip_create(self, path, destination, overwrite=False, include_hidden=True, exclude=None):
        return self._data(self._call({"op":"zip_create","path":self._legacy._path(path,True),
            "destination":self._legacy._path(destination),"overwrite":bool(overwrite),
            "include_hidden":bool(include_hidden),"exclude":list(exclude or [])}))

    def zip_list(self, path, limit=500, cursor=0):
        return self._data(self._call({"op":"zip_list","path":self._legacy._path(path),"limit":int(limit),"cursor":int(cursor)}))

    def zip_test(self, path):
        return self._data(self._call({"op":"zip_test","path":self._legacy._path(path)}))

    def zip_extract(self, path, destination, overwrite=False):
        return self._data(self._call({"op":"zip_extract","path":self._legacy._path(path),
            "destination":self._legacy._path(destination),"overwrite":bool(overwrite)}))

    def db_ping(self):
        return self._data(self._call({"op":"db_ping"}))

    def db_schema(self, limit=100, cursor=0):
        return self._data(self._call({"op":"db_schema","limit":int(limit),"cursor":int(cursor)}))

    def db_query(self, sql, params=None, max_rows=100, offset=0, max_bytes=128*1024):
        return self._data(self._call({"op":"db_query","sql":str(sql),"params":params or [],
            "max_rows":int(max_rows),"offset":int(offset),"max_bytes":int(max_bytes)}))

    def db_execute(self, statements, operation_id=None):
        """Execute one atomic DML batch; operation_id enables safe retries after lost responses."""
        payload = {"op": "db_execute", "statements": statements}
        if operation_id is not None:
            payload["operation_id"] = operation_id
        return self._data(self._call(payload))

    def db_backup_list(self, limit=50, cursor=0):
        return self._data(self._call({"op":"db_backup_list","limit":int(limit),"cursor":int(cursor)}))

    def db_backup_restore(self, backup_id):
        return self._data(self._call({"op":"db_backup_restore","backup_id":str(backup_id)}))

    def db_backup_restore_group(self, backup_ids):
        """Restore a complete FK-related set of table snapshots from one transaction."""
        return self._data(self._call({"op":"db_backup_restore_group","backup_ids":list(backup_ids)}))

    def db_backup_delete(self, backup_id):
        return self._data(self._call({"op":"db_backup_delete","backup_id":str(backup_id)}))

    def db_export_create(self):
        return self._data(self._call({"op":"db_export_create"}))

    def db_export_to_file(self, destination, export_id=None):
        """Download SQL export resumably; keep export ID/partial bytes in sidecar state."""
        import hashlib
        target=pathlib.Path(destination)
        target.parent.mkdir(parents=True,exist_ok=True)
        partial=target.with_name(target.name+".cloudagent-part")
        state_path=target.with_name(target.name+".cloudagent-db-export.json")
        state=self._load_resume_state(state_path)
        if export_id is None and state is not None:
            export_id=str(state.get("export_id") or "") or None
        if export_id is not None and state is not None and state.get("export_id") not in (None,export_id):
            partial.unlink(missing_ok=True)
            state=None
        if export_id is None:
            created=self.db_export_create()
            export_id=str(created["export_id"])
            state={"export_id":export_id,"size_bytes":int(created.get("size_bytes",0)),
                   "sha256":str(created.get("sha256") or "")}
            self._save_resume_state(state_path,state)
        else:
            state=state or {"export_id":export_id}
            state["export_id"]=export_id
            self._save_resume_state(state_path,state)
        offset=partial.stat().st_size if partial.exists() else 0
        digest=hashlib.sha256()
        if offset:
            with partial.open("rb") as existing:
                for block in iter(lambda:existing.read(1024*1024),b""): digest.update(block)
        expected=str(state.get("sha256") or "")
        total=int(state.get("size_bytes",0) or 0)
        if total and offset>total:
            partial.unlink(missing_ok=True); offset=0; digest=hashlib.sha256()
        try:
            with partial.open("ab" if offset else "wb") as out:
                while not total or offset<total:
                    data=self._data(self._call({"op":"db_export_read","export_id":export_id,
                        "offset":offset,"limit":1024*1024}))
                    total=int(data.get("size_bytes",total))
                    expected=str(data.get("sha256") or expected)
                    chunk=base64.b64decode(data.get("content_base64",""),validate=True)
                    if chunk:
                        out.write(chunk); out.flush()
                        digest.update(chunk); offset+=len(chunk)
                    if data.get("eof"): break
                    if not chunk: raise SbxError("Database export download made no progress.")
                    self._save_resume_state(state_path,{"export_id":export_id,"size_bytes":total,
                        "sha256":expected,"received_bytes":offset})
            if offset!=total or (expected and digest.hexdigest()!=expected):
                raise SbxError("Database export size or SHA-256 mismatch.")
            partial.replace(target)
            cleanup_warning=""
            try: self._call({"op":"db_export_delete","export_id":export_id})
            except Exception as exc: cleanup_warning=str(exc)
            state_path.unlink(missing_ok=True)
            return {"path":str(target),"export_id":export_id,"bytes":offset,
                    "sha256":digest.hexdigest(),"cleanup_warning":cleanup_warning}
        except Exception as exc:
            raise SbxError(f"Database export interrupted; resume ID {export_id} retained: {exc}") from exc



def _local_backup_root() -> pathlib.Path:
    configured = str(os.environ.get("CLOUD_AGENT_BACKUP_DIR") or "").strip()
    root = pathlib.Path(configured).expanduser() if configured else BASE.parent / "backups"
    result = root / "local_files"
    result.mkdir(parents=True, exist_ok=True)
    return result


def _local_sha256(path: pathlib.Path) -> str:
    import hashlib
    digest = hashlib.sha256()
    with pathlib.Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _backup_local_file(path: pathlib.Path) -> dict:
    import shutil
    from datetime import datetime, timezone
    target = pathlib.Path(path).expanduser().resolve()
    if not target.is_file():
        raise SbxError(f"Cannot back up a non-file path: {target}")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + "-" + os.urandom(3).hex()
    anchor = target.anchor.replace(":", "").replace("\\", "_").replace("/", "_") or "relative"
    parts = [anchor, *target.parts[1:]] if target.is_absolute() else list(target.parts)
    backup_path = _local_backup_root() / stamp / pathlib.Path(*parts)
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    backup_path = backup_path.with_name(backup_path.name + ".bak")
    original_size = target.stat().st_size
    original_hash = _local_sha256(target)
    shutil.copy2(target, backup_path)
    if backup_path.stat().st_size != original_size or _local_sha256(backup_path) != original_hash:
        backup_path.unlink(missing_ok=True)
        raise SbxError(f"Local backup verification failed; original was not replaced: {target}")
    metadata = {
        "schema": "cloud-agent-local-file-backup/v1",
        "original_path": str(target), "backup_path": str(backup_path),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "size_bytes": original_size, "sha256": original_hash,
    }
    _SiteFilesV2._save_resume_state(pathlib.Path(str(backup_path) + ".json"), metadata)
    return metadata


def write_local_file(path, content, encoding="utf-8") -> dict:
    """Atomically write a local file, backing up and verifying any existing file first."""
    import shutil
    target = pathlib.Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and not target.is_file():
        raise SbxError(f"Cannot replace a directory or non-file path: {target}")
    backup = _backup_local_file(target) if target.is_file() else None
    if isinstance(content, str):
        try:
            raw = content.encode(encoding)
        except (LookupError, UnicodeError) as exc:
            raise SbxError(f"Cannot encode local file content using {encoding}: {exc}") from exc
    elif isinstance(content, (bytes, bytearray, memoryview)):
        raw = bytes(content)
    else:
        raise SbxError("write_local_file content must be str or bytes-like.")
    import hashlib
    digest = hashlib.sha256(raw).hexdigest()
    temporary = target.with_name(f".{target.name}.cloudagent-{os.urandom(6).hex()}.tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        if temporary.stat().st_size != len(raw) or _local_sha256(temporary) != digest:
            raise SbxError(f"Temporary file verification failed before replacement: {target}")
        os.replace(temporary, target)
        if target.stat().st_size != len(raw) or _local_sha256(target) != digest:
            if backup:
                shutil.copy2(backup["backup_path"], target)
            raise SbxError(f"Written file failed size/SHA-256 verification: {target}")
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return {"path": str(target.resolve()), "bytes": len(raw), "sha256": digest, "backup": backup}


def list_local_file_backups(limit=100) -> list[dict]:
    root = _local_backup_root()
    results = []
    metadata_paths = list(root.rglob("*.bak.json"))
    metadata_paths.sort(key=lambda item: item.stat().st_mtime if item.exists() else 0, reverse=True)
    for metadata_path in metadata_paths:
        try:
            item = json.loads(metadata_path.read_text(encoding="utf-8"))
            backup = pathlib.Path(str(item.get("backup_path") or ""))
            item["verified"] = (
                backup.is_file()
                and backup.stat().st_size == int(item.get("size_bytes", -1))
                and _local_sha256(backup) == str(item.get("sha256") or "")
            )
            results.append(item)
        except (OSError, ValueError, TypeError):
            continue
        if len(results) >= max(1, int(limit)):
            break
    return results


def restore_local_file_backup(backup_path) -> dict:
    import shutil
    backup = pathlib.Path(backup_path).expanduser().resolve()
    metadata_path = pathlib.Path(str(backup) + ".json")
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SbxError(f"Backup metadata is unavailable: {metadata_path}") from exc
    if not backup.is_file() or backup.stat().st_size != int(metadata.get("size_bytes", -1)):
        raise SbxError("Local backup is missing or has a different size.")
    if _local_sha256(backup) != str(metadata.get("sha256") or ""):
        raise SbxError("Local backup SHA-256 verification failed.")
    target = pathlib.Path(str(metadata.get("original_path") or "")).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    undo = _backup_local_file(target) if target.is_file() else None
    temporary = target.with_name(f".{target.name}.restore-{os.urandom(6).hex()}.tmp")
    try:
        shutil.copy2(backup, temporary)
        if temporary.stat().st_size != backup.stat().st_size or _local_sha256(temporary) != str(metadata["sha256"]):
            raise SbxError("Restored temporary file failed SHA-256 verification.")
        os.replace(temporary, target)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return {"path": str(target.resolve()), "restored_from": str(backup),
            "sha256": str(metadata["sha256"]), "undo_backup": undo}



files = _SiteFiles()
files_v2 = _SiteFilesV2(files)

def php(filename, code, run=False, timeout=120, raw=False):
    """Отправить PHP-файл обработчику сайта (handler.php). Ключ подставляется сам.

    filename — относительный путь сайта, например «Translate.php» или «assets/app.php».
    code     — обычное содержимое PHP-файла.
    run=False — сохранить файл через аутентифицированный Site Files API; допустим корень
                и обычные папки сайта, кроме защищённых ключей/секретов/служебных файлов.
    run=True — отдельное выполнение PHP. В AppContainer оно остаётся ограничено _sandbox/
               и требует отдельно включённого PHP gateway.
    raw=True — code уже готовый скрипт с FILE_PATH/FILE_CONTENT, отправить как есть;
              в AppContainer broker-режиме запрещено.
    Возвращает dict: status (HTTP), ok, text (ответ), json (если ответ — JSON).
    """
    _require_broker("php")
    if _broker_enabled():
        if raw:
            raise SbxError("raw=True запрещён в режиме AppContainer: передавай обычное содержимое PHP-файла.")
        normalized = str(filename or "").replace("\\", "/")
        if not run:
            # File installation is a data operation, not remote PHP execution.
            # It may target ordinary files anywhere in the web root; the server-side
            # Site Files API still rejects credentials and handler control files.
            return files.write(normalized, code)
        # Executing arbitrary PHP remains a distinct, explicitly gated capability.
        if not normalized.startswith("_sandbox/"):
            raise SbxError("В AppContainer запись в корень доступна через files/сохранение PHP, но запуск PHP разрешён только в _sandbox/.")
        wrapped = _wrap_php(normalized, code)
        if len(wrapped.encode("utf-8")) > 64 * 1024:
            raise SbxError("В режиме AppContainer PHP-скрипт ограничен 64 КиБ.")
        try:
            php_timeout = max(1, min(60, int(timeout)))
            return _broker_request("php", {
                "filename": normalized,
                "code": wrapped,
                "run": True,
                "timeout": php_timeout,
            }, timeout_ms=max(1_000, min(30_000, php_timeout * 1_000)))
        except _BrokerError as exc:
            raise SbxError(str(exc)) from exc

    cfg = _config()
    payload = code if raw else _wrap_php(filename, code)
    data = {"filename": filename, "code": payload}
    if run:
        data["run"] = "1"
    req = urllib.request.Request(
        cfg["url"], data=urllib.parse.urlencode(data).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
                 "X-Api-Key": cfg["api_key"]})
    return _do(req, timeout)


def http(url, method="GET", data=None, headers=None, timeout=30):
    """HTTP/HTTPS request without an API key.

    In AppContainer mode Stage 12F2-C permits read-only GET/HEAD requests only;
    POST bodies, cookies and authorization headers are denied by the host gateway.
    Legacy mode keeps its previous behavior.
    """
    _require_broker("http")
    parsed_url = urllib.parse.urlsplit(str(url))
    if parsed_url.scheme.lower() not in {"http", "https"} or not parsed_url.hostname:
        raise SbxError("http(): поддерживаются только URL с http:// или https://")
    body = None
    hdrs = {"User-Agent": "Mozilla/5.0 (sbx)"}
    hdrs.update(headers or {})
    if isinstance(data, dict):
        body = urllib.parse.urlencode(data).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded; charset=utf-8")
    elif isinstance(data, str):
        body = data.encode("utf-8")
    elif data is not None:
        body = data
    method = method.upper() if (body is None or method != "GET") else "POST"
    appcontainer_broker = _appcontainer_mode() and _broker_enabled()
    if appcontainer_broker and (method not in {"GET", "HEAD"} or body is not None):
        raise SbxError(
            "В изолированном AppContainer HTTP-шлюз Stage 12F2-C разрешает только GET/HEAD без тела запроса."
        )
    if _broker_enabled():
        if body is not None:
            broker_data = {"base64": __import__("base64").b64encode(body).decode("ascii")} if isinstance(body, bytes) else body.decode("utf-8", "replace")
        else:
            broker_data = None
        # The trusted Stage 12F2-C gateway accepts an inactivity timeout of 1–20s.
        # Keep the public sbx.http default (30s) source-compatible, but clamp it
        # before crossing IPC so a call with default arguments is not rejected.
        gateway_timeout = max(1, min(20, int(timeout))) if appcontainer_broker else max(1, min(120, int(timeout)))
        try:
            return _broker_request("http", {
                "url": str(url), "method": method, "data": broker_data,
                "data_encoding": "base64" if isinstance(body, bytes) else "text",
                "headers": {str(k): str(v) for k, v in hdrs.items()},
                "timeout": gateway_timeout,
            }, timeout_ms=max(1_000, min(30_000, int(timeout) * 1_000)))
        except _BrokerError as exc:
            raise SbxError(str(exc)) from exc
    return _do(urllib.request.Request(url, data=body, method=method, headers=hdrs), timeout)


def screenshot(url, filename="shot.png", full_page=False, width=1920, height=1080,
               wait=3, wait_for=None, max_height=8000, timeout=40):
    """Снимок страницы чистым headless Chrome (без ваших кук и входа в админку).
    Файл временно создаётся в рабочей папке задачи; обработчик переносит его в DEEPSEEKCHAT_OUTPUT_DIR на Рабочем столе. В локальную SANDBOX_DIR результаты не записываются."""
    parsed_url = urllib.parse.urlsplit(str(url))
    if parsed_url.scheme.lower() not in {"http", "https"} or not parsed_url.hostname:
        raise SbxError("screenshot(): поддерживаются только URL с http:// или https://")
    if _appcontainer_mode() or _broker_enabled():
        raise SbxError("screenshot() пока отключён в AppContainer; браузерный шлюз будет отдельной частью интеграции.")
    from selenium import webdriver
    from selenium.webdriver.chrome.service import Service
    if "/" in filename or "\\" in filename or not filename.lower().endswith(".png"):
        raise SbxError("filename: только имя .png без пути")
    opts = webdriver.ChromeOptions()
    exe = BASE / "browser" / "chrome" / "chrome.exe"
    if exe.exists():
        opts.binary_location = str(exe)
    for a in ("--headless=new", f"--window-size={int(width)},{int(height)}", "--no-sandbox",
              "--disable-dev-shm-usage", "--lang=ru-RU"):
        opts.add_argument(a)
    drv = BASE / "browser" / "chromedriver.exe"
    driver = webdriver.Chrome(service=Service(str(drv)) if drv.exists() else None, options=opts)
    try:
        driver.set_page_load_timeout(timeout)
        try:
            driver.get(url)
        except Exception as exc:
            print("sbx.screenshot: страница грузилась долго, снимаю что есть:", type(exc).__name__)
        if wait_for:
            from selenium.webdriver.common.by import By
            from selenium.webdriver.support.ui import WebDriverWait
            try:
                WebDriverWait(driver, 15).until(lambda d: d.find_elements(By.CSS_SELECTOR, wait_for))
            except Exception:
                print("sbx.screenshot: элемент не появился:", wait_for)
        time.sleep(max(0, wait))
        page_h = int(driver.execute_script("return document.documentElement.scrollHeight") or height)
        if full_page:
            driver.set_window_size(int(width), min(page_h, int(max_height)))
            time.sleep(1)
        driver.save_screenshot(filename)
        return {"file": filename, "title": driver.title, "page_height": page_h,
                "final_url": driver.current_url}
    finally:
        driver.quit()
