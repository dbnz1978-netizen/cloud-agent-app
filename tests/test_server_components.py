from __future__ import annotations

import base64
import hashlib
import json
import shutil
from pathlib import Path

import pytest

from app.server_components import manager


def _key(domain: str) -> str:
    encoded = base64.b64encode(domain.encode("utf-8")).decode("ascii")
    return f"{'a' * 64}.{encoded}.{'b' * 64}"


class FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200):
        self.payload = payload
        self.status_code = status_code
        self.text = json.dumps(payload)

    def json(self):
        return self.payload


class FakeUpdaterSession:
    def __init__(self, legacy_mode: bool = True):
        self.legacy_mode = legacy_mode
        self.files: dict[str, dict] = {}
        self.previous: dict[str, dict] = {}
        self.calls: list[str] = []
        self.closed = False
        if not legacy_mode:
            for name in manager.MANAGED_FILES:
                self.files[name] = self._missing_entry()

    @staticmethod
    def _missing_entry() -> dict:
        return {
            "exists": False, "readable": False, "size_bytes": None,
            "sha256": None, "syntax_ok": False, "version": None,
        }

    def _set_file(self, name: str, digest: str, size: int, handler_version: str, updater_version: str):
        self.files[name] = {
            "exists": True, "readable": True, "size_bytes": size,
            "sha256": digest, "syntax_ok": True,
            "version": (
                handler_version if name in {"handler.php", "cloud-agent/handler.php"}
                else updater_version if name in {"dch-updater.php", "cloud-agent/updater.php"}
                else None
            ),
        }

    def post(self, url, *, json: dict, headers: dict, timeout):
        assert url.startswith("https://site.example/dch-updater.php")
        assert headers["X-DCH-Updater-Key"] == _key("site.example")
        operation = json["op"]
        self.calls.append(operation)
        if operation == "status":
            return FakeResponse({
                "ok": True,
                "updater_version": "1.0.0" if self.legacy_mode else "1.1.0",
                "files": self.files,
            })
        if operation == "install":
            payload = json["files"]
            self.previous = dict(self.files)
            if self.legacy_mode:
                assert set(payload) == set(manager.LEGACY_MANAGED_FILES)
            else:
                assert set(payload) == set(manager.MANAGED_FILES)
            for name, entry in payload.items():
                content = base64.b64decode(entry["content_base64"], validate=True)
                assert hashlib.sha256(content).hexdigest() == entry["sha256"]
                self._set_file(name, entry["sha256"], len(content), json["handler_version"], json["updater_version"])
            if self.legacy_mode:
                # A fresh request executes the newly installed standalone updater.
                self.legacy_mode = False
                for name in manager.MANAGED_FILES:
                    self.files.setdefault(name, self._missing_entry())
            return FakeResponse({"ok": True, "backup_id": "c" * 24})
        if operation == "rollback":
            self.files = self.previous
            return FakeResponse({"ok": True, "restored": list(self.files)})
        raise AssertionError(f"unexpected updater operation: {operation}")

    def close(self):
        self.closed = True


def test_bundled_package_manifest_matches_final_and_legacy_php_files():
    bundle = manager._load_bundle()
    assert bundle["handler_version"] == "2.3.0"
    assert bundle["updater_version"] == "1.1.0"
    assert set(bundle["files"]) == set(manager.MANAGED_FILES)
    assert set(bundle["legacy_files"]) == set(manager.LEGACY_MANAGED_FILES)
    for group in ("files", "legacy_files"):
        for name, content in bundle[group].items():
            expected = bundle["manifest"][group][name]["sha256"]
            assert hashlib.sha256(content).hexdigest() == expected


def test_sync_site_migrates_old_updater_then_installs_namespaced_files():
    session = FakeUpdaterSession(legacy_mode=True)
    synchronizer = manager.ServerComponentsSynchronizer(session_factory=lambda: session)

    result = synchronizer.sync_site({
        "id": "main", "name": "Основной сайт", "domain": "site.example",
        "updater_key": _key("site.example"),
    })

    assert result["status"] == "updated"
    assert result["handler_version"] == "2.3.0"
    assert result["updater_version"] == "1.1.0"
    assert result["api_check"]["status"] == "skipped"
    assert set(session.files) == set(manager.MANAGED_FILES)
    assert session.calls == ["status", "install", "status", "install", "status"]
    assert session.closed is True


def test_sync_site_does_not_contact_hosting_before_updater_key_is_configured():
    session = FakeUpdaterSession()
    synchronizer = manager.ServerComponentsSynchronizer(session_factory=lambda: session)
    result = synchronizer.sync_site({
        "id": "shop", "name": "Магазин", "domain": "site.example", "updater_key": "",
    })
    assert result["status"] == "setup_required"
    assert session.calls == []


def test_sync_site_installs_namespaced_files_when_new_updater_is_already_present():
    session = FakeUpdaterSession(legacy_mode=False)
    synchronizer = manager.ServerComponentsSynchronizer(session_factory=lambda: session)
    result = synchronizer.sync_site({
        "id": "main", "name": "Основной сайт", "domain": "site.example",
        "updater_key": _key("site.example"),
    })
    assert result["status"] == "updated"
    assert session.calls == ["status", "install", "status"]
    assert set(session.files) == set(manager.MANAGED_FILES)


def test_sync_site_reinstalls_a_file_when_remote_hash_is_wrong():
    session = FakeUpdaterSession(legacy_mode=False)
    for name in manager.MANAGED_FILES:
        session.files[name] = {
            "exists": True, "readable": True, "syntax_ok": True,
            "sha256": "0" * 64, "version": "0.0.1",
        }
    synchronizer = manager.ServerComponentsSynchronizer(session_factory=lambda: session)
    result = synchronizer.sync_site({
        "id": "shop", "name": "Магазин", "domain": "site.example",
        "updater_key": _key("site.example"),
    })
    assert result["status"] == "updated"
    assert result["changed_files"]
    assert session.calls == ["status", "install", "status"]


def test_sync_site_rolls_back_namespaced_install_when_handler_health_check_fails(monkeypatch):
    session = FakeUpdaterSession(legacy_mode=True)
    synchronizer = manager.ServerComponentsSynchronizer(session_factory=lambda: session)

    class FailedHandlerResponse:
        status_code = 403

        @staticmethod
        def json():
            return {"ok": False, "message": "invalid API key"}

    monkeypatch.setattr(manager.requests, "post", lambda *args, **kwargs: FailedHandlerResponse())
    result = synchronizer.sync_site({
        "id": "main", "name": "Основной сайт", "domain": "site.example",
        "updater_key": _key("site.example"), "handler_key": _key("site.example"),
    })

    assert result["status"] == "error"
    assert result["rollback_attempted"] is True
    assert session.calls == ["status", "install", "status", "install", "status", "rollback"]
    # The final rollback retains the working phase-one root handler and updater.
    assert session.files["handler.php"]["exists"] is True
    assert session.files["dch-updater.php"]["exists"] is True
    assert session.files["cloud-agent/handler.php"]["exists"] is False


def test_bundle_integrity_rejects_a_modified_php_file(tmp_path: Path):
    source = manager.component_bundle_root()
    copied = tmp_path / "bundle"
    shutil.copytree(source, copied)
    target = copied / "handler" / "handler.php"
    target.write_text(target.read_text(encoding="utf-8") + "\n// changed\n", encoding="utf-8")
    with pytest.raises(manager.ServerComponentsError, match="Контрольная сумма"):
        manager._load_bundle(copied)
