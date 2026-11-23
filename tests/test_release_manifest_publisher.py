from __future__ import annotations

import pytest

from scripts.publish_update_manifest import build_manifest


def _release():
    names = [
        ("CloudAgent_Python_Source_v1.3.1.zip", 101, 1000, "a"),
        ("CloudAgent_Windows_x64_v1.3.1.zip", 102, 2000, "b"),
        ("CloudAgentUpdater.exe", 103, 3000, "c"),
        ("SHA256SUMS.txt", 104, 400, "d"),
    ]
    return {
        "tag_name": "v1.3.1",
        "draft": False,
        "prerelease": False,
        "published_at": "2026-11-20T09:30:00Z",
        "body": "Исправления Cloud Agent.",
        "html_url": "https://github.com/dbnz1978-netizen/cloud-agent-app/releases/tag/v1.3.1",
        "assets": [
            {"name": name, "id": asset_id, "size": size}
            for name, asset_id, size, _digest in names
        ],
    }, "\n".join(
        f"{digest * 64}  {name}"
        for name, _asset_id, _size, digest in names[:3]
    )


def test_build_manifest_uses_all_release_packages_and_checksums():
    release, checksum_text = _release()

    manifest = build_manifest(release, checksum_text, "Кураторские заметки для выпуска.")

    assert manifest["latest_version"] == "1.3.1"
    assert manifest["minimum_version"] == "1.3.1"
    assert manifest["packages"]["python"]["asset_id"] == 101
    assert manifest["packages"]["windows-x64"]["filename"] == "CloudAgent_Windows_x64_v1.3.1.zip"
    assert manifest["packages"]["updater"]["sha256"] == "c" * 64
    assert manifest["release_notes"] == "Кураторские заметки для выпуска."
    assert manifest["release_url"] == ""


def test_build_manifest_rejects_a_draft_release():
    release, checksum_text = _release()
    release["draft"] = True

    with pytest.raises(ValueError, match="published stable"):
        build_manifest(release, checksum_text, "Тестовые заметки.")


def test_build_manifest_rejects_missing_release_assets():
    release, checksum_text = _release()
    release["assets"] = release["assets"][:-1]

    with pytest.raises(ValueError, match="missing required assets"):
        build_manifest(release, checksum_text, "Тестовые заметки.")


def test_build_manifest_rejects_missing_or_invalid_checksum():
    release, checksum_text = _release()

    with pytest.raises(ValueError, match="SHA-256 checksum"):
        build_manifest(release, checksum_text.replace("a" * 64, "not-a-hash"), "Тестовые заметки.")


def test_build_manifest_rejects_invalid_tag():
    release, checksum_text = _release()
    release["tag_name"] = "latest"

    with pytest.raises(ValueError, match="stable vX.Y.Z"):
        build_manifest(release, checksum_text, "Тестовые заметки.")



def test_build_manifest_can_set_a_lower_minimum_supported_version(monkeypatch):
    release, checksum_text = _release()
    monkeypatch.setenv("CLOUD_AGENT_MINIMUM_VERSION", "1.2.0")

    manifest = build_manifest(release, checksum_text, "Тестовые заметки.")

    assert manifest["latest_version"] == "1.3.1"
    assert manifest["minimum_version"] == "1.2.0"


def test_build_manifest_rejects_minimum_version_newer_than_release(monkeypatch):
    release, checksum_text = _release()
    monkeypatch.setenv("CLOUD_AGENT_MINIMUM_VERSION", "1.4.0")

    with pytest.raises(ValueError, match="cannot be newer"):
        build_manifest(release, checksum_text, "Тестовые заметки.")


def test_build_manifest_does_not_copy_github_attribution_or_private_links():
    release, checksum_text = _release()
    release["body"] = "Изменения by @dbnz1978-netizen in https://github.com/dbnz1978-netizen/cloud-agent-app/pull/30"
    release["html_url"] = "https://github.com/dbnz1978-netizen/cloud-agent-app/releases/tag/v1.3.1"

    manifest = build_manifest(release, checksum_text, "Исправлена проверка адресов обработчика.")

    assert manifest["release_notes"] == "Исправлена проверка адресов обработчика."
    assert manifest["release_url"] == ""
    assert "github.com" not in str(manifest)
    assert "@dbnz1978-netizen" not in str(manifest)
