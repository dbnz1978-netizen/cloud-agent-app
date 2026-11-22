import hashlib
import json
from pathlib import Path

import pytest

from app.updater.instructions import (
    INSTRUCTIONS_REPOSITORY,
    INSTRUCTIONS_BRANCH,
    INSTRUCTIONS_SCHEMA,
    InstructionsSyncError,
    parse_instructions_manifest,
)


ROOT = Path(__file__).resolve().parents[1]
INSTRUCTION_ROOT = ROOT / "bootstrap" / "package" / "CHATGPT_INSTRUCTIONS"


def test_canonical_instruction_manifest_matches_all_documents():
    raw = (INSTRUCTION_ROOT / "manifest.json").read_bytes()
    document = json.loads(raw.decode("utf-8"))
    manifest = parse_instructions_manifest(document)

    assert document["source_repository"] == INSTRUCTIONS_REPOSITORY
    assert document["source_branch"] == INSTRUCTIONS_BRANCH
    assert document["schema"] == INSTRUCTIONS_SCHEMA
    assert document["instruction_version"] == "1.2.4"
    for item in manifest.documents:
        # Git checkout on Windows may convert LF to CRLF. The Git blob and the
        # downloaded Contents API payload use LF, so normalize checkout bytes.
        data = (INSTRUCTION_ROOT / item.filename).read_bytes().replace(b"\r\n", b"\n")
        assert len(data) == item.size_bytes
        assert hashlib.sha256(data).hexdigest() == item.sha256


def test_instruction_manifest_rejects_wrong_repository():
    document = {
        "schema": INSTRUCTIONS_SCHEMA,
        "source_repository": "other/repository",
        "source_branch": INSTRUCTIONS_BRANCH,
        "instruction_version": "1.0.0",
        "published_at": "2026-11-21T00:00:00Z",
        "documents": [],
    }
    with pytest.raises(InstructionsSyncError):
        parse_instructions_manifest(document)


def test_instruction_manifest_rejects_path_traversal():
    document = {
        "schema": INSTRUCTIONS_SCHEMA,
        "source_repository": INSTRUCTIONS_REPOSITORY,
        "source_branch": INSTRUCTIONS_BRANCH,
        "instruction_version": "1.0.0",
        "published_at": "2026-11-21T00:00:00Z",
        "documents": [{
            "path": "../CHATGPT_CLOUD_AGENT_PROMPT_RU.md",
            "size_bytes": 10,
            "sha256": "0" * 64,
        }],
    }
    with pytest.raises(InstructionsSyncError):
        parse_instructions_manifest(document)
