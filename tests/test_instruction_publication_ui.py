from __future__ import annotations


def test_instruction_publication_verification_accepts_nine_documents_and_manifest():
    from app.ui.streams import is_instruction_publication_verified

    assert is_instruction_publication_verified({
        "verified": True,
        "verified_documents": 9,
        "verified_files": 10,
        "expected_files": 10,
        "manifest_verified": True,
    })


def test_instruction_publication_verification_is_not_hardcoded_to_document_count():
    from app.ui.streams import is_instruction_publication_verified

    assert is_instruction_publication_verified({
        "verified": True,
        "verified_documents": 12,
        "verified_files": 13,
        "expected_files": 13,
        "manifest_verified": True,
    })


def test_instruction_publication_verification_rejects_missing_or_mismatched_manifest():
    from app.ui.streams import is_instruction_publication_verified

    assert not is_instruction_publication_verified({
        "verified": True,
        "verified_documents": 9,
        "verified_files": 9,
        "expected_files": 10,
        "manifest_verified": False,
    })
    assert not is_instruction_publication_verified({
        "verified": True,
        "verified_documents": 9,
        "verified_files": 10,
        "expected_files": 10,
        "manifest_verified": False,
    })
