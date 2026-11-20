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
    {"op": "db_backup_restore", "backup_id": "../not-a-backup"},
    {"op": "db_backup_delete", "backup_id": "invalid"},
    {"op": "zip_extract", "path": "backup.zip", "destination": "../outside"},
])
def test_site_files_v2_rejects_malformed_or_escaping_requests(payload):
    with pytest.raises(NetworkPolicyError):
        _validate_site_files_payload(payload)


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
