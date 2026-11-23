from __future__ import annotations

import base64
import hashlib
import json
import shutil
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app.server_components import manager


def _key(domain: str) -> str:
    encoded = base64.b64encode(domain.encode("utf-8")).decode("ascii")
    return f"{'a' * 64}.{encoded}.{'b' * 64}"


class FakeResponse:
    def __init__(self, payload: dict | None, status_code: int = 200, text: str = ""):
        self.payload = payload
        self.status_code = status_code
        self.text = text or (json.dumps(payload) if payload is not None else "")

    def json(self):
        if self.payload is None:
            raise ValueError("not JSON")
        return self.payload


class FakeUpdaterSession:
    """Models legacy root, six-file, compact v1.2 and unified-key v1.3 updaters."""

    def __init__(self, mode: str = "v1.0", missing_file: str | None = None):
        self.mode = mode
        self.bundle = manager._load_bundle()
        self.calls: list[str] = []
        self.closed = False
        self.previous_mode = ""
        self.previous_files: dict[str, dict] = {}
        self.missing_file = missing_file
        self.root_bridges = mode == "v1.1"
        self.files = self._status_files(mode)

    @staticmethod
    def _entry(digest: str, version: str | None = None) -> dict:
        return {
            "exists": True, "readable": True, "size_bytes": 123,
            "sha256": digest, "syntax_ok": True, "version": version,
        }

    def _status_files(self, mode: str) -> dict[str, dict]:
        if mode == "v1.0":
            return {
                name: self._entry(self.bundle["manifest"]["legacy_files"][name]["sha256"])
                for name in manager.LEGACY_MANAGED_FILES
            }
        if mode == "v1.1":
            files = {}
            for name in manager.MIGRATION_FILES:
                digest = self.bundle["manifest"]["migration_files"][name]["sha256"]
                version = None
                if name == "cloud-agent/handler.php":
                    version = self.bundle["handler_version"]
                elif name == "cloud-agent/updater.php":
                    digest = self.bundle["manifest"]["legacy_files"]["dch-updater.php"]["sha256"]
                    version = "1.1.0"
                files[name] = self._entry(digest, version)
            return files
        files = {
            name: self._entry(self.bundle["manifest"]["files"][name]["sha256"])
            for name in manager.MANAGED_FILES
        }
        if mode == "v1.2":
            # The prior compact release has a different updater checksum.
            files["cloud-agent/updater.php"] = self._entry("0" * 64, "1.2.0")
        if self.missing_file:
            files[self.missing_file] = self._entry("0" * 64, "0.0.1")
        return files

    def post(self, url, *, json: dict, headers: dict, timeout):
        assert headers["X-DCH-Updater-Key"] == _key("site.example")
        path = urlsplit(url).path
        assert path in {manager.NEW_UPDATER_ENDPOINT, manager.OLD_UPDATER_ENDPOINT}
        self.calls.append(f"{json['op']}:{path}")

        if self.mode == "v1.0" and path == manager.NEW_UPDATER_ENDPOINT:
            return FakeResponse(None, 404, "Not Found")

        operation = json["op"]
        if operation == "status":
            version = {"v1.0": "1.0.0", "v1.1": "1.1.0", "v1.2": "1.2.0", "v1.3": "1.3.0"}[self.mode]
            return FakeResponse({"ok": True, "updater_version": version, "files": self.files})

        if operation == "install":
            payload = json["files"]
            self.previous_mode = self.mode
            self.previous_files = dict(self.files)
            if self.mode == "v1.0":
                assert path == manager.OLD_UPDATER_ENDPOINT
                assert set(payload) == set(manager.LEGACY_MANAGED_FILES)
                self.mode = "v1.1"
                self.root_bridges = True
                self.files = self._status_files("v1.1")
            elif self.mode == "v1.1":
                assert set(payload) == set(manager.MIGRATION_FILES)
                self.mode = "v1.3"
                self.files = self._status_files("v1.3")
            else:
                assert set(payload) == set(manager.MANAGED_FILES)
                self.mode = "v1.3"
                # The deliberately corrupted/missing entry is repaired by this install.
                self.missing_file = None
                self.files = self._status_files("v1.3")
            for name, entry in payload.items():
                raw = base64.b64decode(entry["content_base64"], validate=True)
                assert hashlib.sha256(raw).hexdigest() == entry["sha256"]
            return FakeResponse({"ok": True, "backup_id": "c" * 24})

        if operation == "prune_legacy_bridges":
            removed = ["handler.php", "handler_security.php", "dch-updater.php"] if self.root_bridges else []
            self.root_bridges = False
            return FakeResponse({"ok": True, "removed": removed, "preserved": []})

        if operation == "rollback":
            self.mode = self.previous_mode
            self.files = self.previous_files
            return FakeResponse({"ok": True, "restored": list(self.files)})

        raise AssertionError(f"unexpected updater operation: {operation}")

    def close(self):
        self.closed = True



@pytest.fixture(autouse=True)
def successful_handler_capability_check(monkeypatch):
    class Response:
        status_code = 200

        @staticmethod
        def json():
            return {"ok": True, "capabilities": {"handler": {"version": "2.4.0"}}}

    monkeypatch.setattr(manager.requests, "post", lambda *args, **kwargs: Response())

def test_bundled_package_manifest_has_three_final_files_and_migration_resources():
    bundle = manager._load_bundle()
    assert bundle["handler_version"] == "2.4.0"
    assert bundle["updater_version"] == "1.3.0"
    assert set(bundle["files"]) == set(manager.MANAGED_FILES)
    assert len(bundle["files"]) == 3
    assert set(bundle["migration_files"]) == set(manager.MIGRATION_FILES)
    assert set(bundle["legacy_files"]) == set(manager.LEGACY_MANAGED_FILES)
    for group in ("files", "migration_files", "legacy_files"):
        for name, content in bundle[group].items():
            expected = bundle["manifest"][group][name]["sha256"]
            assert hashlib.sha256(content).hexdigest() == expected


def test_sync_site_migrates_v10_then_reduces_installation_to_three_files():
    session = FakeUpdaterSession("v1.0")
    synchronizer = manager.ServerComponentsSynchronizer(session_factory=lambda: session)

    result = synchronizer.sync_site({
        "id": "main", "name": "Основной сайт", "domain": "site.example",
        "hosting_key": _key("site.example"),
    })

    assert result["status"] == "updated"
    assert result["handler_version"] == "2.4.0"
    assert result["updater_version"] == "1.3.0"
    assert result["api_check"]["status"] == "ok"
    assert set(session.files) == set(manager.MANAGED_FILES)
    assert session.root_bridges is False
    assert set(result["removed_bridges"]) == {"handler.php", "handler_security.php", "dch-updater.php"}
    assert session.calls == [
        f"status:{manager.NEW_UPDATER_ENDPOINT}",
        f"status:{manager.OLD_UPDATER_ENDPOINT}",
        f"install:{manager.OLD_UPDATER_ENDPOINT}",
        f"status:{manager.OLD_UPDATER_ENDPOINT}",
        f"install:{manager.OLD_UPDATER_ENDPOINT}",
        f"status:{manager.NEW_UPDATER_ENDPOINT}",
        f"prune_legacy_bridges:{manager.NEW_UPDATER_ENDPOINT}",
    ]
    assert session.closed is True


def test_sync_site_migrates_v114_six_file_installation_to_three_files():
    session = FakeUpdaterSession("v1.1")
    synchronizer = manager.ServerComponentsSynchronizer(session_factory=lambda: session)
    result = synchronizer.sync_site({
        "id": "main", "name": "Основной сайт", "domain": "site.example",
        "hosting_key": _key("site.example"),
    })
    assert result["status"] == "updated"
    assert set(session.files) == set(manager.MANAGED_FILES)
    assert session.root_bridges is False
    assert session.calls == [
        f"status:{manager.NEW_UPDATER_ENDPOINT}",
        f"install:{manager.NEW_UPDATER_ENDPOINT}",
        f"status:{manager.NEW_UPDATER_ENDPOINT}",
        f"prune_legacy_bridges:{manager.NEW_UPDATER_ENDPOINT}",
    ]


def test_sync_site_does_not_contact_hosting_before_hosting_key_is_configured():
    session = FakeUpdaterSession()
    synchronizer = manager.ServerComponentsSynchronizer(session_factory=lambda: session)
    result = synchronizer.sync_site({
        "id": "shop", "name": "Магазин", "domain": "site.example", "hosting_key": "",
    })
    assert result["status"] == "setup_required"
    assert session.calls == []


def test_sync_site_repairs_a_missing_or_modified_file_in_compact_installation():
    session = FakeUpdaterSession("v1.3", missing_file="cloud-agent/handler.php")
    synchronizer = manager.ServerComponentsSynchronizer(session_factory=lambda: session)
    result = synchronizer.sync_site({
        "id": "shop", "name": "Магазин", "domain": "site.example",
        "hosting_key": _key("site.example"),
    })
    assert result["status"] == "updated"
    assert result["changed_files"] == ["cloud-agent/handler.php"]
    assert session.calls == [
        f"status:{manager.NEW_UPDATER_ENDPOINT}",
        f"install:{manager.NEW_UPDATER_ENDPOINT}",
        f"status:{manager.NEW_UPDATER_ENDPOINT}",
        f"prune_legacy_bridges:{manager.NEW_UPDATER_ENDPOINT}",
    ]


def test_sync_site_keeps_an_already_correct_compact_installation_unchanged():
    session = FakeUpdaterSession("v1.3")
    synchronizer = manager.ServerComponentsSynchronizer(session_factory=lambda: session)
    result = synchronizer.sync_site({
        "id": "shop", "name": "Магазин", "domain": "site.example",
        "hosting_key": _key("site.example"),
    })
    assert result["status"] == "ok"
    assert len(result["files"]) == 3
    assert session.calls == [
        f"status:{manager.NEW_UPDATER_ENDPOINT}",
        f"prune_legacy_bridges:{manager.NEW_UPDATER_ENDPOINT}",
    ]


def test_sync_site_rolls_back_namespaced_install_when_handler_health_check_fails(monkeypatch):
    session = FakeUpdaterSession("v1.1")
    synchronizer = manager.ServerComponentsSynchronizer(session_factory=lambda: session)

    class FailedHandlerResponse:
        status_code = 403

        @staticmethod
        def json():
            return {"ok": False, "message": "invalid API key"}

    monkeypatch.setattr(manager.requests, "post", lambda *args, **kwargs: FailedHandlerResponse())
    result = synchronizer.sync_site({
        "id": "main", "name": "Основной сайт", "domain": "site.example",
        "hosting_key": _key("site.example"), "handler_key": _key("site.example"),
    })

    assert result["status"] == "error"
    assert result["rollback_attempted"] is True
    assert session.calls == [
        f"status:{manager.NEW_UPDATER_ENDPOINT}",
        f"install:{manager.NEW_UPDATER_ENDPOINT}",
        f"status:{manager.NEW_UPDATER_ENDPOINT}",
        f"rollback:{manager.NEW_UPDATER_ENDPOINT}",
    ]
    # The failed health check happens before root compatibility shims are pruned.
    assert session.root_bridges is True
    assert session.mode == "v1.1"


def test_bundle_integrity_rejects_a_modified_php_file(tmp_path: Path):
    source = manager.component_bundle_root()
    copied = tmp_path / "bundle"
    shutil.copytree(source, copied)
    target = copied / "handler" / "handler.php"
    target.write_text(target.read_text(encoding="utf-8") + "\n// changed\n", encoding="utf-8")
    with pytest.raises(manager.ServerComponentsError, match="Контрольная сумма"):
        manager._load_bundle(copied)
