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
    def __init__(self):
        self.files: dict[str, dict] = {}
        self.previous: dict[str, dict] = {}
        self.calls: list[str] = []
        self.closed = False

    def post(self, url, *, json: dict, headers: dict, timeout):
        assert url.startswith("https://site.example/dch-updater.php")
        assert headers["X-DCH-Updater-Key"] == _key("site.example")
        operation = json["op"]
        self.calls.append(operation)
        if operation == "status":
            return FakeResponse({"ok": True, "updater_version": "1.0.0", "files": self.files})
        if operation == "install":
            self.previous = dict(self.files)
            for name, entry in json["files"].items():
                content = base64.b64decode(entry["content_base64"], validate=True)
                assert hashlib.sha256(content).hexdigest() == entry["sha256"]
                self.files[name] = {
                    "exists": True,
                    "readable": True,
                    "size_bytes": len(content),
                    "sha256": entry["sha256"],
                    "syntax_ok": True,
                    "version": (
                        json["handler_version"] if name == "handler.php"
                        else json["updater_version"] if name == "dch-updater.php"
                        else None
                    ),
                }
            return FakeResponse({"ok": True, "backup_id": "c" * 24})
        if operation == "rollback":
            self.files = self.previous
            return FakeResponse({"ok": True, "restored": list(self.files)})
        raise AssertionError(f"unexpected updater operation: {operation}")

    def close(self):
        self.closed = True


def test_bundled_package_manifest_matches_every_embedded_php_file():
    bundle = manager._load_bundle()
    assert bundle["handler_version"] == "2.2.0"
    assert bundle["updater_version"] == "1.0.0"
    assert set(bundle["files"]) == set(manager.MANAGED_FILES)
    for name, content in bundle["files"].items():
        expected = bundle["manifest"]["files"][name]["sha256"]
        assert hashlib.sha256(content).hexdigest() == expected


def test_sync_site_installs_missing_handler_files_from_the_embedded_package():
    session = FakeUpdaterSession()
    synchronizer = manager.ServerComponentsSynchronizer(session_factory=lambda: session)

    result = synchronizer.sync_site({
        "id": "main",
        "name": "Основной сайт",
        "domain": "site.example",
        "updater_key": _key("site.example"),
    })

    assert result["status"] == "updated"
    assert result["handler_version"] == "2.2.0"
    assert result["api_check"]["status"] == "skipped"
    assert set(session.files) == set(manager.MANAGED_FILES)
    assert session.calls == ["status", "install", "status"]
    assert session.closed is True


def test_sync_site_does_not_contact_hosting_before_updater_key_is_configured():
    session = FakeUpdaterSession()
    synchronizer = manager.ServerComponentsSynchronizer(session_factory=lambda: session)

    result = synchronizer.sync_site({
        "id": "shop",
        "name": "Магазин",
        "domain": "site.example",
        "updater_key": "",
    })

    assert result["status"] == "setup_required"
    assert session.calls == []


def test_sync_site_reinstalls_a_file_when_remote_hash_is_wrong():
    bundle = manager._load_bundle()
    session = FakeUpdaterSession()
    for name in manager.MANAGED_FILES:
        session.files[name] = {
            "exists": True,
            "readable": True,
            "syntax_ok": True,
            "sha256": "0" * 64,
            "version": "0.0.1",
        }
    synchronizer = manager.ServerComponentsSynchronizer(session_factory=lambda: session)

    result = synchronizer.sync_site({
        "id": "shop",
        "name": "Магазин",
        "domain": "site.example",
        "updater_key": _key("site.example"),
    })

    assert result["status"] == "updated"
    assert result["changed_files"]
    assert session.calls == ["status", "install", "status"]


def test_sync_site_rolls_back_when_post_install_handler_health_check_fails(monkeypatch):
    session = FakeUpdaterSession()
    synchronizer = manager.ServerComponentsSynchronizer(session_factory=lambda: session)

    class FailedHandlerResponse:
        status_code = 403

        @staticmethod
        def json():
            return {"ok": False, "message": "invalid API key"}

    monkeypatch.setattr(manager.requests, "post", lambda *args, **kwargs: FailedHandlerResponse())
    result = synchronizer.sync_site({
        "id": "main",
        "name": "Основной сайт",
        "domain": "site.example",
        "updater_key": _key("site.example"),
        "handler_key": _key("site.example"),
    })

    assert result["status"] == "error"
    assert result["rollback_attempted"] is True
    assert session.calls == ["status", "install", "status", "rollback"]
    assert session.files == {}


def test_bundle_integrity_rejects_a_modified_php_file(tmp_path: Path):
    source = manager.component_bundle_root()
    copied = tmp_path / "bundle"
    shutil.copytree(source, copied)
    target = copied / "handler" / "handler.php"
    target.write_text(target.read_text(encoding="utf-8") + "\n// changed\n", encoding="utf-8")

    with pytest.raises(manager.ServerComponentsError, match="Контрольная сумма"):
        manager._load_bundle(copied)
