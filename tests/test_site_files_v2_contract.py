from __future__ import annotations

import pytest

from sandbox.network_gateway import NetworkPolicyError, _validate_site_files_payload


def test_site_files_v2_accepts_capabilities_and_pagination():
    assert _validate_site_files_payload({"op": "capabilities"}) == {"op": "capabilities"}
    page = _validate_site_files_payload({"op": "list", "path": "assets", "limit": 1000, "cursor": 2000})
    assert page["cursor"] == 2000
    assert page["limit"] == 1000


def test_site_files_v2_accepts_resume_and_archive_operations():
    upload = _validate_site_files_payload({
        "op": "upload_begin",
        "path": "backups/site.zip",
        "total_bytes": 10,
        "sha256": "a" * 64,
        "create_parents": True,
        "overwrite": False,
    })
    assert upload["path"] == "backups/site.zip"
    archive = _validate_site_files_payload({
        "op": "zip_create", "path": "public", "destination": "backups/public.zip",
        "overwrite": False, "include_hidden": True, "exclude": [".git"],
    })
    assert archive["destination"] == "backups/public.zip"


def test_site_files_v2_accepts_database_and_backup_restore_requests():
    query = _validate_site_files_payload({
        "op": "db_query", "sql": "SELECT id FROM products",
        "params": [], "max_rows": 50, "offset": 0, "max_bytes": 8192,
    })
    assert query["sql"].startswith("SELECT")
    write = _validate_site_files_payload({
        "op": "db_execute",
        "statements": [{"sql": "UPDATE products SET price = ? WHERE id = ?", "params": [1200, 7]}],
    })
    assert write["statements"][0]["sql"].startswith("UPDATE")
    retry_id = "db-operation-20261122-0001"
    write_with_retry = _validate_site_files_payload({
        "op": "db_execute", "operation_id": retry_id,
        "statements": [
            {"sql": "INSERT INTO products (title) VALUES (?)", "params": ["Item"]},
            {"sql": "INSERT INTO product_specs (product_id, name) VALUES (?, ?)",
             "params": [{"$ref": {"statement": 1, "field": "last_insert_id"}}, "Engine"]},
        ],
    })
    assert write_with_retry["operation_id"] == retry_id
    group = _validate_site_files_payload({
        "op": "db_backup_restore_group", "backup_ids": ["a" * 32, "b" * 32],
    })
    assert len(group["backup_ids"]) == 2
    backup_list = _validate_site_files_payload({"op": "db_backup_list", "limit": 20, "cursor": 0})
    assert backup_list["limit"] == 20
    backup_restore = _validate_site_files_payload({
        "op": "db_backup_restore", "backup_id": "a" * 32,
    })
    assert backup_restore["backup_id"] == "a" * 32
    backup_delete = _validate_site_files_payload({"op": "db_backup_delete", "backup_id": "b" * 32})
    assert backup_delete["backup_id"] == "b" * 32
    restore = _validate_site_files_payload({
        "op": "backup_restore", "backup_id": "private-backups/app/file.bak",
        "destination": "app/file.php",
    })
    assert restore["destination"] == "app/file.php"


@pytest.mark.parametrize("payload", [
    {"op": "list", "path": "../secret", "limit": 10, "cursor": 0},
    {"op": "read", "path": "assets/main.css", "offset": -1, "limit": 10},
    {"op": "read", "path": "assets/main.css", "offset": 0, "limit": 1024 * 1024 + 1},
    {"op": "upload_begin", "path": "app/a.bin", "total_bytes": 1, "sha256": "bad"},
    {"op": "upload_chunk", "upload_id": "x", "offset": 0, "content_base64": "YQ=="},
    {"op": "backup_restore", "backup_id": "private-backups/../secret", "destination": "app/a.php"},
    {"op": "db_execute", "statements": []},
    {"op": "db_execute", "statements": ["DROP TABLE products"]},
    {"op": "db_execute", "operation_id": "short", "statements": ["INSERT INTO t (v) VALUES (?)"]},
    {"op": "db_backup_restore_group", "backup_ids": []},
    {"op": "db_backup_restore_group", "backup_ids": ["../invalid"]},
    {"op": "db_backup_restore", "backup_id": "../not-a-backup"},
    {"op": "db_backup_delete", "backup_id": "invalid"},
    {"op": "zip_extract", "path": "backup.zip", "destination": "../outside"},
])
def test_site_files_v2_rejects_malformed_or_escaping_requests(payload):
    with pytest.raises(NetworkPolicyError):
        _validate_site_files_payload(payload)


def test_db_retry_and_group_restore_methods_forward_exact_payloads():
    from sandbox.sbx import _SiteFilesV2

    class FakeLegacy:
        def __init__(self):
            self.calls = []

        @staticmethod
        def _path(path, allow_root=False):
            return path

        def _call(self, payload):
            self.calls.append(payload)
            return {"ok": True, "json": {"ok": True, "fs": {"accepted": True}}}

    legacy = FakeLegacy()
    api = _SiteFilesV2(legacy)
    api.db_execute(
        [{"sql": "INSERT INTO parent (title) VALUES (?)", "params": ["one"]}],
        operation_id="db-operation-20261122-0002",
    )
    api.db_backup_restore_group(["a" * 32, "b" * 32])

    assert legacy.calls == [
        {
            "op": "db_execute",
            "statements": [{"sql": "INSERT INTO parent (title) VALUES (?)", "params": ["one"]}],
            "operation_id": "db-operation-20261122-0002",
        },
        {"op": "db_backup_restore_group", "backup_ids": ["a" * 32, "b" * 32]},
    ]


def test_db_execute_omits_operation_id_when_not_requested():
    from sandbox.sbx import _SiteFilesV2

    class FakeLegacy:
        def __init__(self):
            self.calls = []

        def _call(self, payload):
            self.calls.append(payload)
            return {"ok": True, "json": {"ok": True, "fs": {"accepted": True}}}

    legacy = FakeLegacy()
    api = _SiteFilesV2(legacy)
    api.db_execute(["INSERT INTO t (v) VALUES ('x')"])
    assert legacy.calls == [{"op": "db_execute", "statements": ["INSERT INTO t (v) VALUES ('x')"]}]


def _site_files_v2_with_pages(pages):
    from sandbox.sbx import _SiteFilesV2

    class FakeLegacy:
        def __init__(self):
            self.pages = list(pages)
            self.calls = []

        @staticmethod
        def _path(path, allow_root=False):
            return path

        def _call(self, payload):
            self.calls.append(payload)
            if payload["op"] == "walk_close":
                return {"ok": True, "json": {"ok": True, "fs": {"closed": True}}}
            page = self.pages.pop(0)
            return {"ok": True, "json": {"ok": True, "fs": page}}

    legacy = FakeLegacy()
    return _SiteFilesV2(legacy), legacy


def test_walk_all_reads_every_page_and_closes_snapshot():
    from sandbox.sbx import SbxError

    walker, legacy = _site_files_v2_with_pages([
        {
            "items": [{"path": "content/veh/a.txt"}],
            "scan_id": "scan-1",
            "next_cursor": 1,
            "has_more": True,
            "scan_truncated": False,
        },
        {
            "items": [{"path": "content/veh/b.txt"}],
            "scan_id": "scan-1",
            "next_cursor": None,
            "has_more": False,
            "scan_truncated": False,
        },
    ])
    result = walker.walk_all("content/veh", limit=1)
    assert [item["path"] for item in result] == [
        "content/veh/a.txt", "content/veh/b.txt"
    ]
    assert legacy.calls[-1] == {"op": "walk_close", "scan_id": "scan-1"}


def test_walk_all_raises_instead_of_returning_first_page_when_server_truncates():
    import pytest
    from sandbox.sbx import SbxError

    walker, legacy = _site_files_v2_with_pages([
        {
            "items": [{"path": "content/veh/partial.txt"}],
            "scan_id": "scan-truncated",
            "next_cursor": None,
            "has_more": False,
            "scan_truncated": True,
        },
    ])
    with pytest.raises(SbxError, match="incomplete"):
        walker.walk_all("content/veh")
    assert legacy.calls[-1] == {"op": "walk_close", "scan_id": "scan-truncated"}


def test_walk_all_closes_snapshot_when_later_page_is_truncated():
    from sandbox.sbx import SbxError

    walker, legacy = _site_files_v2_with_pages([
        {
            "items": [{"path": "content/veh/a.txt"}],
            "scan_id": "scan-2",
            "next_cursor": 1,
            "has_more": True,
            "scan_truncated": False,
        },
        {
            "items": [{"path": "content/veh/partial.txt"}],
            "scan_id": "scan-2",
            "next_cursor": None,
            "has_more": False,
            "scan_truncated": True,
        },
    ])
    with pytest.raises(SbxError, match="incomplete"):
        walker.walk_all("content/veh", limit=1)
    assert legacy.calls[-1] == {"op": "walk_close", "scan_id": "scan-2"}


def test_walk_all_refuses_to_claim_complete_list_without_snapshot_cursor():
    from sandbox.sbx import SbxError

    walker, legacy = _site_files_v2_with_pages([
        {
            "items": [{"path": "content/veh/a.txt"}],
            "has_more": True,
            "next_cursor": 1,
            "scan_truncated": False,
        },
    ])
    with pytest.raises(SbxError, match="no scan_id"):
        walker.walk_all("content/veh")



def test_site_file_overwrite_saves_verified_backup_before_upload(tmp_path):
    import base64
    import hashlib
    from sandbox.sbx import _SiteFilesV2
    source = tmp_path / "new.txt"
    source.write_bytes(b"new content")
    backup_file = tmp_path / "old.txt.bak"
    backup_file.write_bytes(b"old content")
    backup = {
        "schema":"cloud-agent-site-file-backup/v1", "remote_path":"assets/main.txt",
        "backup_path":str(backup_file), "size_bytes":len(b"old content"),
        "sha256":hashlib.sha256(b"old content").hexdigest(),
    }
    calls = []
    received = bytearray()
    class FakeLegacy:
        @staticmethod
        def _path(path, allow_root=False):
            return path
        def _call(self, payload):
            calls.append(payload)
            if payload["op"] == "upload_begin":
                return {"fs":{"upload_id":"upload-1","next_offset":0}}
            if payload["op"] == "upload_chunk":
                block = base64.b64decode(payload["content_base64"])
                received.extend(block)
                return {"fs":{"received_bytes":len(received)}}
            if payload["op"] == "upload_commit":
                return {"fs":{"bytes":len(received),"sha256":hashlib.sha256(received).hexdigest()}}
            raise AssertionError(payload["op"])
    api = _SiteFilesV2(FakeLegacy())
    api._data = lambda response: response["fs"]
    order = []
    def backup_first(path):
        order.append("backup")
        assert path == "assets/main.txt"
        return backup
    api._backup_remote_file = backup_first
    original_call = api._call
    def ordered_call(payload):
        order.append(payload["op"])
        return original_call(payload)
    api._call = ordered_call
    result = api.write_file("assets/main.txt", source, overwrite=True, chunk_size=64)
    assert order[:2] == ["backup","upload_begin"]
    begin = next(call for call in calls if call["op"] == "upload_begin")
    assert begin["expected_target_sha256"] == backup["sha256"]
    assert bytes(received) == b"new content"
    assert result["backup"]["backup_path"] == str(backup_file)


def test_site_file_overwrite_stops_when_backup_fails(tmp_path):
    from sandbox.sbx import SbxError, _SiteFilesV2
    source = tmp_path / "new.txt"
    source.write_bytes(b"new content")
    calls = []
    class FakeLegacy:
        @staticmethod
        def _path(path, allow_root=False):
            return path
        def _call(self, payload):
            calls.append(payload)
            raise AssertionError("Upload must not start without a backup.")
    api = _SiteFilesV2(FakeLegacy())
    api._data = lambda response: response["fs"]
    def fail_backup(path):
        raise SbxError("old file cannot be backed up")
    api._backup_remote_file = fail_backup
    with pytest.raises(SbxError, match="cannot be backed up"):
        api.write_file("assets/main.txt", source, overwrite=True)
    assert calls == []


def test_local_write_creates_verified_backup_and_restore_keeps_undo_copy(tmp_path, monkeypatch):
    import hashlib
    from pathlib import Path
    from sandbox import sbx
    sandbox_root = tmp_path / "sandbox"
    sandbox_root.mkdir()
    monkeypatch.setattr(sbx, "BASE", sandbox_root)
    target = tmp_path / "site" / "config.txt"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"before")
    result = sbx.write_local_file(target, "after", encoding="utf-8")
    assert target.read_bytes() == b"after"
    backup_path = Path(result["backup"]["backup_path"])
    assert backup_path.read_bytes() == b"before"
    assert result["backup"]["sha256"] == hashlib.sha256(b"before").hexdigest()
    backups = sbx.list_local_file_backups()
    assert backups and backups[0]["verified"] is True
    restored = sbx.restore_local_file_backup(backup_path)
    assert target.read_bytes() == b"before"
    assert restored["undo_backup"] is not None
    assert len(sbx.list_local_file_backups()) >= 2



def test_site_files_v2_distinguishes_missing_file_from_other_errors():
    from sandbox.sbx import SbxError, SbxFileNotFoundError, _SiteFilesV2

    class FakeLegacy:
        @staticmethod
        def _path(path, allow_root=False):
            return path

        def _call(self, payload):
            if payload["path"] == "public/missing.jpg":
                return {
                    "status": 404,
                    "ok": False,
                    "json": {
                        "ok": False,
                        "error_code": "file_not_found",
                        "operation": payload["op"],
                        "path": payload["path"],
                        "message": "Файл не найден.",
                    },
                }
            if payload["path"] == "public/forbidden.jpg":
                return {
                    "status": 403,
                    "ok": False,
                    "json": {
                        "ok": False,
                        "error_code": "site_files_operation_rejected",
                        "message": "Доступ запрещён.",
                    },
                }
            return {
                "status": 200,
                "ok": True,
                "json": {
                    "ok": True,
                    "fs": {
                        "path": payload["path"],
                        "type": "file",
                        "size": 12,
                        "sha256": "a" * 64,
                    },
                },
            }

    api = _SiteFilesV2(FakeLegacy())
    assert api.exists("public/present.jpg") is True
    assert api.stat("public/present.jpg")["size"] == 12
    assert api.hash("public/present.jpg")["sha256"] == "a" * 64

    assert api.exists("public/missing.jpg") is False
    with pytest.raises(SbxFileNotFoundError) as error:
        api.hash("public/missing.jpg")
    assert error.value.error_code == "file_not_found"
    assert error.value.path == "public/missing.jpg"

    with pytest.raises(SbxFileNotFoundError):
        api.stat("public/missing.jpg")
    with pytest.raises(SbxError, match="Доступ запрещён"):
        api.exists("public/forbidden.jpg")
