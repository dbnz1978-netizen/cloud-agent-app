from pathlib import Path


def test_source_launcher_defaults_to_hidden_mode_and_keeps_visible_debug_mode():
    root = Path(__file__).resolve().parents[1]
    launcher = (root / "run_source.bat").read_text(encoding="utf-8")
    hidden_vbs = (root / "run_source_hidden.vbs").read_text(encoding="utf-8")
    debug_launcher = (root / "run_source_debug.bat").read_text(encoding="utf-8")
    assert "--background" in launcher
    assert "--visible" in launcher
    assert "wscript.exe" in launcher.lower()
    assert "shell.Run command, 0, False" in hidden_vbs
    assert "run_source.bat" in debug_launcher
    assert "-m venv" in launcher
    assert "requirements-runtime.txt" in launcher
    assert "-X faulthandler" in launcher
    assert "-m app.main" in launcher
    assert "pythonw.exe" not in launcher.lower()
    assert 'start "Cloud Agent"' not in launcher
    assert "pause" in launcher.lower()
    assert "CLOUD_AGENT_CONSOLE=1" not in launcher
    assert "build.bat" not in launcher
    assert "PyInstaller" not in launcher


def test_runtime_requirements_do_not_include_pyinstaller():
    root = Path(__file__).resolve().parents[1]
    requirements = (root / "requirements-runtime.txt").read_text(encoding="utf-8").lower()
    assert "pyside6" in requirements
    assert "requests" in requirements
    assert "pyinstaller" not in requirements


def test_long_lived_instance_lock_keeps_qt_pid_based_stale_detection():
    root = Path(__file__).resolve().parents[1]
    source = (root / "app" / "main.py").read_text(encoding="utf-8")
    assert "setStaleLockTime(0)" in source
    assert "getLockInfo()" in source
    assert "removeStaleLockFile()" not in source
