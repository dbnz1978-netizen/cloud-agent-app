from pathlib import Path


def test_shared_service_is_included_as_a_file_beside_the_controller_module():
    root = Path(__file__).resolve().parents[1]
    shared_service = root / "app" / "sandbox" / "shared_service.py"
    spec = (root / "CloudAgent.spec").read_text(encoding="utf-8")

    assert shared_service.is_file()
    assert '("app/sandbox/shared_service.py", "app/sandbox")' in spec
