from __future__ import annotations

"""Automatically unlocked portable secret storage for Cloud Agent.

Secrets remain AES-256-GCM encrypted. A random 256-bit key is stored in a
sidecar file beside the vault so the complete application folder can move
between computers without a password. Anyone with both files can decrypt the
secrets; use normal Windows account and folder permissions to protect them.
An obsolete password-protected vault is deleted when automatic mode is first
enabled; no backup or password prompt is created. Legacy DPAPI values remain
readable for migration.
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
_VAULT_VERSION = 2
_AAD = b"CloudAgent portable secret vault v1"
_AAD_AUTO = b"CloudAgent portable secret vault v2"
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
    """AES-GCM secret store with a generated, portable key and no startup password."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.key_path = self.path.with_name(self.path.name + ".key")
        self._lock = threading.RLock()
        self._key: bytearray | None = None
        self._salt: bytes | None = None
        self._password_based = False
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
        if n not in {1 << 14, 1 << 15, 1 << 16, 1 << 17} or r != 8 or p != 1:
            raise VaultError("Параметры шифрования хранилища не поддерживаются.")
        return Scrypt(salt=salt, length=_KEY_LENGTH, n=n, r=r, p=p).derive(
            password.encode("utf-8")
        )

    def _read_document(self) -> dict:
        if self.path.is_symlink():
            raise VaultError("Файл хранилища не может быть символической ссылкой.")
        if not self.exists:
            raise VaultError("Файл зашифрованного хранилища не найден.")
        size = self.path.stat().st_size
        if size <= 0 or size > _MAX_VAULT_BYTES:
            raise VaultError("Размер файла зашифрованного хранилища недопустим.")
        try:
            document = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError, UnicodeDecodeError) as exc:
            raise VaultError(f"Не удалось прочитать хранилище: {exc}") from exc
        if not isinstance(document, dict) or document.get("format") != _VAULT_FORMAT:
            raise VaultError("Формат хранилища не распознан.")
        if document.get("version") not in {1, 2}:
            raise VaultError("Версия зашифрованного хранилища не поддерживается.")
        return document

    @staticmethod
    def _validate_secrets(payload: object) -> dict[str, dict[str, str]]:
        stored = payload.get("secrets") if isinstance(payload, dict) else None
        if not isinstance(stored, dict):
            raise VaultError("Содержимое хранилища имеет неверный формат.")
        for secret_id, entry in stored.items():
            if not _SECRET_ID_RE.fullmatch(str(secret_id)) or not isinstance(entry, dict):
                raise VaultError("В хранилище обнаружена некорректная запись.")
            if not isinstance(entry.get("value"), str):
                raise VaultError("Значение секрета имеет неверный формат.")
        return stored

    def _write_key_file(self, key: bytes) -> None:
        if len(key) != _KEY_LENGTH:
            raise VaultError("Длина ключа хранилища недопустима.")
        if self.key_path.is_symlink():
            raise VaultError("Файл ключа хранилища не может быть символической ссылкой.")
        self.key_path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=".vault-key-", suffix=".tmp", dir=self.key_path.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(key)
                stream.flush()
                os.fsync(stream.fileno())
            if self.key_path.exists():
                raise VaultError("Файл автоматического ключа уже существует.")
            os.replace(temp_name, self.key_path)
            if os.name != "nt":
                try:
                    self.key_path.chmod(stat.S_IRUSR | stat.S_IWUSR)
                except OSError:
                    pass
        finally:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass

    def _read_key_file(self) -> bytes:
        if self.key_path.is_symlink() or not self.key_path.is_file():
            raise VaultError("Не найден автоматический ключ хранилища. Не удаляй файл secrets.vault.key.")
        try:
            key = self.key_path.read_bytes()
        except OSError as exc:
            raise VaultError(f"Не удалось прочитать автоматический ключ хранилища: {exc}") from exc
        if len(key) != _KEY_LENGTH:
            raise VaultError("Файл автоматического ключа хранилища повреждён.")
        return key

    @_synchronized
    def create(self, password: str) -> None:
        """Create a legacy v1 vault for backwards-compatibility tests only."""
        if self.exists:
            raise VaultExistsError("Зашифрованное хранилище уже существует.")
        password = self._validate_password(password)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._salt = secrets.token_bytes(_SALT_LENGTH)
        self._key = bytearray(
            self._derive_key(password, self._salt, _SCRYPT_N, _SCRYPT_R, _SCRYPT_P)
        )
        self._password_based = True
        self._secrets = {}
        try:
            self._write()
        except Exception:
            self.lock()
            raise

    @_synchronized
    def create_automatic(self) -> None:
        """Create a passwordless portable vault and its random sidecar key."""
        if self.exists or self.key_path.exists():
            raise VaultExistsError("Файл хранилища или его ключ уже существует.")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        key = secrets.token_bytes(_KEY_LENGTH)
        self._write_key_file(key)
        self._key = bytearray(key)
        self._salt = None
        self._password_based = False
        self._secrets = {}
        try:
            self._write()
        except Exception:
            self.lock()
            try:
                self.key_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    @_synchronized
    def unlock_automatic(self) -> None:
        """Automatically unlock v2 vaults; signal once-only migration for v1."""
        if not self.exists:
            # A sidecar without a vault contains no credentials and can be
            # safely regenerated (for example, after an interrupted first run).
            if self.key_path.is_symlink():
                raise VaultError("Файл ключа хранилища не может быть символической ссылкой.")
            self.key_path.unlink(missing_ok=True)
            self.create_automatic()
            return
        document = self._read_document()
        if document.get("version") == 1:
            # The owner confirmed that no keys were entered. Drop the obsolete
            # password-protected file instead of asking for, or retaining, its
            # password/contents. There is deliberately no backup copy.
            self.lock()
            self.path.unlink()
            if self.key_path.is_symlink():
                raise VaultError("Файл ключа хранилища не может быть символической ссылкой.")
            self.key_path.unlink(missing_ok=True)
            self.create_automatic()
            return
        cipher = document.get("cipher")
        if not isinstance(cipher, dict) or cipher.get("name") != "AES-256-GCM":
            raise VaultError("Алгоритм шифрования хранилища не поддерживается.")
        nonce = _b64d(cipher.get("nonce"), "cipher.nonce")
        ciphertext = _b64d(cipher.get("ciphertext"), "cipher.ciphertext")
        if len(nonce) != _NONCE_LENGTH:
            raise VaultError("Длина криптографических параметров хранилища неверна.")
        key = self._read_key_file()
        try:
            plaintext = AESGCM(key).decrypt(nonce, ciphertext, _AAD_AUTO)
            stored = self._validate_secrets(json.loads(plaintext.decode("utf-8")))
        except InvalidTag as exc:
            raise VaultError("Автоматический ключ не соответствует файлу хранилища или файл повреждён.") from exc
        except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise VaultError(f"Содержимое хранилища повреждено: {exc}") from exc
        self.lock()
        self._key = bytearray(key)
        self._salt = None
        self._password_based = False
        self._secrets = stored

    @_synchronized
    def unlock(self, password: str) -> None:
        """Compatibility path used only for the one-time v1-to-v2 migration."""
        self.lock()
        document = self._read_document()
        if document.get("version") == 2:
            self.unlock_automatic()
            return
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
        try:
            key = self._derive_key(
                self._validate_password(password), salt,
                int(kdf.get("n", 0)), int(kdf.get("r", 0)), int(kdf.get("p", 0)),
            )
            plaintext = AESGCM(key).decrypt(nonce, ciphertext, _AAD)
            stored = self._validate_secrets(json.loads(plaintext.decode("utf-8")))
        except InvalidTag as exc:
            raise VaultUnlockError("Мастер-пароль неверен или файл хранилища повреждён.") from exc
        except (OSError, ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise VaultError(f"Не удалось прочитать хранилище: {exc}") from exc
        self._salt = salt
        self._key = bytearray(key)
        self._password_based = True
        self._secrets = stored

    @_synchronized
    def convert_to_automatic(self) -> None:
        """Re-encrypt an unlocked legacy vault with a random portable key."""
        if self._key is None or not self._password_based:
            raise VaultError("Для переноса нужно сначала разблокировать старое хранилище.")
        if self.key_path.exists():
            raise VaultError("Файл автоматического ключа уже существует; автоматический перенос остановлен для сохранения данных.")
        old_key, old_salt, old_mode = self._key, self._salt, self._password_based
        new_key = secrets.token_bytes(_KEY_LENGTH)
        self._write_key_file(new_key)
        self._key = bytearray(new_key)
        self._salt = None
        self._password_based = False
        try:
            self._write()
        except Exception:
            for index in range(len(self._key)):
                self._key[index] = 0
            self._key, self._salt, self._password_based = old_key, old_salt, old_mode
            try:
                self.key_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        for index in range(len(old_key)):
            old_key[index] = 0

    @_synchronized
    def lock(self) -> None:
        if self._key is not None:
            for index in range(len(self._key)):
                self._key[index] = 0
        self._key = None
        self._salt = None
        self._password_based = False
        self._secrets.clear()

    @_synchronized
    def _require_unlocked(self) -> bytes:
        if self._key is None:
            raise VaultLockedError("Хранилище секретов не разблокировано.")
        return bytes(self._key)

    @_synchronized
    def _write(self) -> None:
        key = self._require_unlocked()
        plaintext = json.dumps(
            {"secrets": self._secrets}, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        nonce = secrets.token_bytes(_NONCE_LENGTH)
        if self._password_based:
            if self._salt is None:
                raise VaultError("У старого хранилища отсутствует соль шифрования.")
            ciphertext = AESGCM(key).encrypt(nonce, plaintext, _AAD)
            document = {
                "format": _VAULT_FORMAT, "version": 1,
                "kdf": {
                    "name": "scrypt", "n": _SCRYPT_N, "r": _SCRYPT_R,
                    "p": _SCRYPT_P, "salt": _b64e(self._salt),
                },
                "cipher": {"name": "AES-256-GCM", "nonce": _b64e(nonce),
                           "ciphertext": _b64e(ciphertext)},
            }
        else:
            if self._read_key_file() != key:
                raise VaultError("Файл автоматического ключа не совпадает с ключом открытого хранилища.")
            ciphertext = AESGCM(key).encrypt(nonce, plaintext, _AAD_AUTO)
            document = {
                "format": _VAULT_FORMAT, "version": 2,
                "cipher": {"name": "AES-256-GCM", "nonce": _b64e(nonce),
                           "ciphertext": _b64e(ciphertext)},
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
        raise VaultError("Мастер-пароли больше не используются. Хранилище автоматически разблокируется при запуске.")


class VaultMigrationRequired(VaultError):
    """Raised when an old password-protected vault needs its one-time conversion."""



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


def unlock_automatic_vault(path: Path | None = None) -> None:
    configure_default_vault(path).unlock_automatic()


def convert_vault_to_automatic(path: Path | None = None) -> None:
    configure_default_vault(path).convert_to_automatic()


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
