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
    {"op": "zip_extract", "path": "backup.zip", "destination": "../outside"},
])
def test_site_files_v2_rejects_malformed_or_escaping_requests(payload):
    with pytest.raises(NetworkPolicyError):
        _validate_site_files_payload(payload)
