from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from sandbox.task_dispatcher import dispatch_many


def test_capabilities_lists_registered_operations(tmp_path):
    result = dispatch_many(
        {"task": {"name": "system.capabilities", "parameters": {}}},
        input_root=tmp_path,
        output_root=tmp_path / "out",
    )
    assert result["status"] == "completed"
    names = {item["name"] for item in result["results"][0]["result"]["tasks"]}
    assert {"filesystem.list", "archive.inspect", "archive.extract", "archive.create"} <= names


def test_write_and_read_task_output(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    result = dispatch_many(
        {"tasks": [
            {"id": "write", "name": "filesystem.write_text",
             "parameters": {"output_path": "reports/note.txt", "text": "Привет"}},
            {"id": "read", "name": "filesystem.read_text",
             "parameters": {"path": str(output / "reports" / "note.txt"), "max_bytes": 100}},
        ]},
        input_root=tmp_path,
        output_root=output,
    )
    assert result["status"] == "completed"
    assert (output / "reports" / "note.txt").read_text(encoding="utf-8") == "Привет"
    assert result["results"][1]["result"]["text"] == "Привет"


def test_archive_inspect_and_extract(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "a.txt").write_text("archive data", encoding="utf-8")
    archive_path = tmp_path / "bundle.zip"
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.write(source / "a.txt", "nested/a.txt")

    output = tmp_path / "out"
    output.mkdir()
    result = dispatch_many(
        {"tasks": [
            {"name": "archive.inspect", "parameters": {"path": str(archive_path)}},
            {"name": "archive.extract", "parameters": {"path": str(archive_path), "extract_to": "unpacked"}},
        ]},
        input_root=tmp_path,
        output_root=output,
    )
    assert result["status"] == "completed"
    assert (output / "unpacked" / "nested" / "a.txt").read_text(encoding="utf-8") == "archive data"
    assert result["results"][0]["result"]["crc_verified"] is True


def test_archive_traversal_is_rejected_before_writing(tmp_path):
    archive_path = tmp_path / "malicious.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("../escaped.txt", "bad")
    output = tmp_path / "out"
    output.mkdir()
    result = dispatch_many(
        {"task": {"name": "archive.extract", "parameters": {"path": str(archive_path)}}},
        input_root=tmp_path,
        output_root=output,
    )
    assert result["status"] == "failed"
    assert not (tmp_path / "escaped.txt").exists()
    assert not (output / "extracted").exists()


def test_unknown_task_stops_sequence_and_reports_partial_results(tmp_path):
    output = tmp_path / "out"
    output.mkdir()
    result = dispatch_many(
        {"tasks": [
            {"name": "system.capabilities", "parameters": {}},
            {"name": "not.allowed", "parameters": {}},
        ]},
        input_root=tmp_path,
        output_root=output,
    )
    assert result["status"] == "failed"
    assert result["completed_tasks"] == 1
    assert result["failed_index"] == 1
    assert len(result["results"]) == 1


def test_sensitive_fields_are_rejected(tmp_path):
    output = tmp_path / "out"
    output.mkdir()
    result = dispatch_many(
        {"task": {"name": "system.capabilities", "parameters": {"api_key": "not-a-secret"}}},
        input_root=tmp_path,
        output_root=output,
    )
    assert result["status"] == "failed"
    assert "Secret-bearing" in result["error"]
