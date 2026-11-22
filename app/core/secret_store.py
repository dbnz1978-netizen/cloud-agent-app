from __future__ import annotations

"""Portable encrypted secret storage for Cloud Agent.

The vault travels with the portable application folder. It is encrypted with
AES-256-GCM; the key is derived from a user-supplied master password using
scrypt. The password is never persisted. Legacy DPAPI values remain readable
on the computer/profile where they were created so they can be migrated once.
"""

import base64
import ctypes
import json
import os
import re
import secrets
import stat
import tempfile
import threading
import uuid
from ctypes import wintypes
from datetime import datetime, timezone
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt


_PREFIX_DPAPI = "dpapi:v1:"
_PREFIX_LEGACY_PORTABLE = "portable-test:v1:"
_PREFIX_VAULT = "vault:v1:"
_VAULT_FORMAT = "cloud-agent-portable-vault"
_VAULT_VERSION = 1
_AAD = b"CloudAgent portable secret vault v1"
_SCRYPT_N = 1 << 15
_SCRYPT_R = 8
_SCRYPT_P = 1
_KEY_LENGTH = 32
_SALT_LENGTH = 16
_NONCE_LENGTH = 12
_MAX_VAULT_BYTES = 16 * 1024 * 1024
_SECRET_ID_RE = re.compile(r"^[0-9a-f]{32}$")


class VaultError(RuntimeError):
    """Base class for secret-vault errors."""


class VaultLockedError(VaultError):
    """Raised when a secret is accessed while the vault is locked."""


class VaultUnlockError(VaultError):
    """Raised when the master password cannot decrypt the vault."""


class VaultExistsError(VaultError):
    """Raised when attempting to create an existing vault."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _synchronized(method):
    """Serialize vault reads, mutations and writes across app worker threads."""
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapper


def _b64e(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


def _b64d(value: object, field: str) -> bytes:
    if not isinstance(value, str) or not value:
        raise VaultError(f"Некорректное поле хранилища: {field}.")
    try:
        return base64.b64decode(value.encode("ascii"), validate=True)
    except Exception as exc:
        raise VaultError(f"Повреждено поле хранилища: {field}.") from exc


class PortableVault:
    """Encrypted key/value store saved entirely inside the application folder."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._key: bytearray | None = None
        self._salt: bytes | None = None
        self._secrets: dict[str, dict[str, str]] = {}

    @property
    def exists(self) -> bool:
        return self.path.is_file() and not self.path.is_symlink()

    @property
    def unlocked(self) -> bool:
        return self._key is not None

    @staticmethod
    def _validate_password(password: str) -> str:
        value = str(password or "")
        if len(value) < 12:
            raise VaultError("Мастер-пароль должен содержать не менее 12 символов.")
        if len(value.encode("utf-8")) > 1024:
            raise VaultError("Мастер-пароль слишком длинный.")
        return value

    @staticmethod
    def _derive_key(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
        # Do not accept arbitrary KDF parameters from a file: cap their cost to
        # prevent a tampered vault from causing excessive resource consumption.
        if n not in {1 << 14, 1 << 15, 1 << 16, 1 << 17} or r != 8 or p != 1:
            raise VaultError("Параметры шифрования хранилища не поддерживаются.")
        return Scrypt(salt=salt, length=_KEY_LENGTH, n=n, r=r, p=p).derive(
            password.encode("utf-8")
        )

    @_synchronized
    def create(self, password: str) -> None:
        if self.exists:
            raise VaultExistsError("Зашифрованное хранилище уже существует.")
        password = self._validate_password(password)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._salt = secrets.token_bytes(_SALT_LENGTH)
        self._key = bytearray(
            self._derive_key(password, self._salt, _SCRYPT_N, _SCRYPT_R, _SCRYPT_P)
        )
        self._secrets = {}
        try:
            self._write()
        except Exception:
            self.lock()
            raise

    @_synchronized
    def unlock(self, password: str) -> None:
        self.lock()
        if self.path.is_symlink():
            raise VaultError("Файл хранилища не может быть символической ссылкой.")
        if not self.exists:
            raise VaultError("Файл зашифрованного хранилища не найден.")
        try:
            size = self.path.stat().st_size
            if size <= 0 or size > _MAX_VAULT_BYTES:
                raise VaultError("Размер файла зашифрованного хранилища недопустим.")
            document = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(document, dict):
                raise VaultError("Формат хранилища не распознан.")
            if document.get("format") != _VAULT_FORMAT or document.get("version") != _VAULT_VERSION:
                raise VaultError("Версия зашифрованного хранилища не поддерживается.")
            kdf = document.get("kdf")
            cipher = document.get("cipher")
            if not isinstance(kdf, dict) or not isinstance(cipher, dict):
                raise VaultError("В хранилище отсутствуют параметры шифрования.")
            if kdf.get("name") != "scrypt" or cipher.get("name") != "AES-256-GCM":
                raise VaultError("Алгоритм шифрования хранилища не поддерживается.")
            salt = _b64d(kdf.get("salt"), "kdf.salt")
            nonce = _b64d(cipher.get("nonce"), "cipher.nonce")
            ciphertext = _b64d(cipher.get("ciphertext"), "cipher.ciphertext")
            if len(salt) != _SALT_LENGTH or len(nonce) != _NONCE_LENGTH:
                raise VaultError("Длина криптографических параметров хранилища неверна.")
            n, r, p = int(kdf.get("n", 0)), int(kdf.get("r", 0)), int(kdf.get("p", 0))
            password = str(password or "")
            key = self._derive_key(password, salt, n, r, p)
            plaintext = AESGCM(key).decrypt(nonce, ciphertext, _AAD)
            payload = json.loads(plaintext.decode("utf-8"))
            stored = payload.get("secrets") if isinstance(payload, dict) else None
            if not isinstance(stored, dict):
                raise VaultError("Содержимое хранилища имеет неверный формат.")
            for secret_id, entry in stored.items():
                if not _SECRET_ID_RE.fullmatch(str(secret_id)) or not isinstance(entry, dict):
                    raise VaultError("В хранилище обнаружена некорректная запись.")
                if not isinstance(entry.get("value"), str):
                    raise VaultError("Значение секрета имеет неверный формат.")
            self.lock()
            self._salt = salt
            self._key = bytearray(key)
            self._secrets = stored
        except InvalidTag as exc:
            raise VaultUnlockError("Мастер-пароль неверен или файл хранилища повреждён.") from exc
        except (OSError, ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise VaultError(f"Не удалось прочитать хранилище: {exc}") from exc

    @_synchronized
    def lock(self) -> None:
        if self._key is not None:
            for index in range(len(self._key)):
                self._key[index] = 0
        self._key = None
        self._salt = None
        self._secrets.clear()

    @_synchronized
    def _require_unlocked(self) -> tuple[bytes, bytes]:
        if self._key is None or self._salt is None:
            raise VaultLockedError("Зашифрованное хранилище заблокировано. Перезапусти Cloud Agent и введи мастер-пароль.")
        return bytes(self._key), self._salt

    @_synchronized
    def _write(self) -> None:
        key, salt = self._require_unlocked()
        plaintext = json.dumps(
            {"secrets": self._secrets},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        nonce = secrets.token_bytes(_NONCE_LENGTH)
        ciphertext = AESGCM(key).encrypt(nonce, plaintext, _AAD)
        document = {
            "format": _VAULT_FORMAT,
            "version": _VAULT_VERSION,
            "kdf": {
                "name": "scrypt", "n": _SCRYPT_N, "r": _SCRYPT_R,
                "p": _SCRYPT_P, "salt": _b64e(salt),
            },
            "cipher": {
                "name": "AES-256-GCM", "nonce": _b64e(nonce),
                "ciphertext": _b64e(ciphertext),
            },
        }
        encoded = json.dumps(document, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        if len(encoded) > _MAX_VAULT_BYTES:
            raise VaultError("Хранилище превышает допустимый размер 16 МБ.")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=".secrets-", suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, self.path)
            if os.name != "nt":
                try:
                    self.path.chmod(stat.S_IRUSR | stat.S_IWUSR)
                except OSError:
                    pass
        finally:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass

    @_synchronized
    def put(self, label: str, value: str) -> str:
        self._require_unlocked()
        secret_value = str(value or "")
        if not secret_value:
            return ""
        secret_id = uuid.uuid4().hex
        self._secrets[secret_id] = {
            "label": str(label or "Секрет")[:160],
            "value": secret_value,
            "created_at": _utc_now(),
            "updated_at": _utc_now(),
        }
        try:
            self._write()
        except Exception:
            self._secrets.pop(secret_id, None)
            raise
        return _PREFIX_VAULT + secret_id

    @_synchronized
    def get(self, reference: str) -> str:
        self._require_unlocked()
        value = str(reference or "")
        if not value.startswith(_PREFIX_VAULT):
            raise VaultError("Некорректная ссылка на секрет.")
        secret_id = value[len(_PREFIX_VAULT):]
        if not _SECRET_ID_RE.fullmatch(secret_id):
            raise VaultError("Некорректная ссылка на секрет.")
        entry = self._secrets.get(secret_id)
        if not entry:
            raise VaultError("Секрет не найден в переносимом хранилище.")
        return str(entry["value"])

    @_synchronized
    def delete(self, reference: str) -> None:
        self._require_unlocked()
        secret_id = str(reference or "")[len(_PREFIX_VAULT):]
        if not _SECRET_ID_RE.fullmatch(secret_id) or secret_id not in self._secrets:
            return
        previous = self._secrets.pop(secret_id)
        try:
            self._write()
        except Exception:
            self._secrets[secret_id] = previous
            raise

    @_synchronized
    def change_password(self, new_password: str) -> None:
        new_password = self._validate_password(new_password)
        _old_key, _old_salt = self._require_unlocked()
        new_salt = secrets.token_bytes(_SALT_LENGTH)
        new_key = self._derive_key(new_password, new_salt, _SCRYPT_N, _SCRYPT_R, _SCRYPT_P)
        old_key, old_salt = self._key, self._salt
        self._key = bytearray(new_key)
        self._salt = new_salt
        try:
            self._write()
        except Exception:
            if self._key is not None:
                for index in range(len(self._key)):
                    self._key[index] = 0
            self._key = old_key
            self._salt = old_salt
            raise
        if old_key is not None:
            for index in range(len(old_key)):
                old_key[index] = 0


def _default_vault_path() -> Path:
    from app.core.paths import VAULT_PATH
    return VAULT_PATH


_default_vault: PortableVault | None = None


def configure_default_vault(path: Path | None = None) -> PortableVault:
    global _default_vault
    # An omitted path means "use the already configured vault"; it must not
    # silently switch a caller from a selected portable folder to APP_ROOT.
    # Pass an explicit Path to switch stores.
    if path is None and _default_vault is not None:
        return _default_vault
    target = Path(path) if path is not None else Path(_default_vault_path())
    if _default_vault is None or _default_vault.path.resolve() != target.resolve():
        if _default_vault is not None:
            _default_vault.lock()
        _default_vault = PortableVault(target)
    return _default_vault


def get_default_vault() -> PortableVault:
    return configure_default_vault()


def vault_exists(path: Path | None = None) -> bool:
    return configure_default_vault(path).exists


def vault_unlocked() -> bool:
    return get_default_vault().unlocked


def create_vault(password: str, path: Path | None = None) -> None:
    configure_default_vault(path).create(password)


def unlock_vault(password: str, path: Path | None = None) -> None:
    configure_default_vault(path).unlock(password)


def lock_vault() -> None:
    if _default_vault is not None:
        _default_vault.lock()


def change_vault_password(new_password: str) -> None:
    get_default_vault().change_password(new_password)


def protect_secret(value: str, label: str = "Секрет") -> str:
    secret = str(value or "")
    if not secret:
        return ""
    return get_default_vault().put(label, secret)


def delete_secret_reference(reference: str) -> None:
    if str(reference or "").startswith(_PREFIX_VAULT):
        get_default_vault().delete(reference)


def is_vault_reference(value: str) -> bool:
    return str(value or "").startswith(_PREFIX_VAULT)


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def _dpapi_transform(raw: bytes, *, decrypt: bool) -> bytes:
    if os.name != "nt":
        raise RuntimeError("Windows DPAPI is available only on Windows.")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    blob_ptr = ctypes.POINTER(_DataBlob)
    crypt32.CryptProtectData.argtypes = [
        blob_ptr, wintypes.LPCWSTR, blob_ptr, ctypes.c_void_p,
        ctypes.c_void_p, wintypes.DWORD, blob_ptr,
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    crypt32.CryptUnprotectData.argtypes = [
        blob_ptr, ctypes.POINTER(wintypes.LPWSTR), blob_ptr,
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, blob_ptr,
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    source_buffer = ctypes.create_string_buffer(raw, len(raw))
    source = _DataBlob(len(raw), ctypes.cast(source_buffer, ctypes.POINTER(ctypes.c_ubyte)))
    destination = _DataBlob()
    if decrypt:
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(source), None, None, None, None, 0x1, ctypes.byref(destination)
        )
    else:
        description = ctypes.c_wchar_p("Cloud Agent legacy secret")
        ok = crypt32.CryptProtectData(
            ctypes.byref(source), description, None, None, None, 0x1, ctypes.byref(destination)
        )
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(destination.pbData, destination.cbData)
    finally:
        if destination.pbData:
            kernel32.LocalFree(destination.pbData)


def unprotect_secret(value: str) -> str:
    stored = str(value or "")
    if not stored:
        return ""
    if stored.startswith(_PREFIX_VAULT):
        return get_default_vault().get(stored)
    if stored.startswith(_PREFIX_DPAPI):
        payload = base64.b64decode(stored[len(_PREFIX_DPAPI):], validate=True)
        return _dpapi_transform(payload, decrypt=True).decode("utf-8")
    # Read-only compatibility for development builds that used a base64 marker.
    if stored.startswith(_PREFIX_LEGACY_PORTABLE):
        payload = base64.b64decode(stored[len(_PREFIX_LEGACY_PORTABLE):], validate=True)
        return payload.decode("utf-8")
    # Legacy configuration could contain raw secrets. Startup migration moves
    # these into the encrypted vault and removes them from the config file.
    return stored
