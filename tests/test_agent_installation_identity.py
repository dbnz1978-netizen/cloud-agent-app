from __future__ import annotations

import re

from app.core.config import ConfigStore


def test_installation_id_is_generated_once_and_survives_config_reload(tmp_path):
    config_path = tmp_path / "config.json"
    first = ConfigStore(config_path)
    first_cloud = first.snapshot()["cloud_agent"]
    installation_id = first_cloud["installation_id"]

    assert re.fullmatch(r"[0-9a-f]{32}", installation_id)
    first.save({"cloud_agent": {
        "agent_tombstones": [
            {"id": "removed-agent", "deleted_at": "2026-11-25T10:00:00Z"}
        ]
    }})

    second = ConfigStore(config_path)
    second_cloud = second.snapshot()["cloud_agent"]
    assert second_cloud["installation_id"] == installation_id
    assert second_cloud["agent_tombstones"] == [
        {"id": "removed-agent", "deleted_at": "2026-11-25T10:00:00Z"}
    ]


def test_each_new_portable_installation_receives_a_different_identity(tmp_path):
    first = ConfigStore(tmp_path / "first" / "config.json")
    second = ConfigStore(tmp_path / "second" / "config.json")
    assert first.snapshot()["cloud_agent"]["installation_id"] != second.snapshot()["cloud_agent"]["installation_id"]
