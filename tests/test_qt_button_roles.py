from __future__ import annotations

import re
from pathlib import Path


def test_main_uses_only_qmessagebox_button_roles_available_in_pyside6():
    source = (Path(__file__).resolve().parents[1] / "app" / "main.py").read_text(encoding="utf-8")
    used_roles = set(re.findall(r"QMessageBox\.ButtonRole\.(\w+)", source))
    # QMessageBox.ButtonRole values provided by Qt 6 / PySide6.
    supported_roles = {
        "InvalidRole", "AcceptRole", "RejectRole", "DestructiveRole",
        "ActionRole", "HelpRole", "YesRole", "NoRole", "ResetRole", "ApplyRole",
    }
    assert used_roles, "No QMessageBox.ButtonRole references found"
    assert used_roles <= supported_roles, f"Unsupported QMessageBox button roles: {sorted(used_roles - supported_roles)}"
    assert "AbortRole" not in used_roles
