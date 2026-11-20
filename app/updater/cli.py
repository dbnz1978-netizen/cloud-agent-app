from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from app.updater.installer import InstallerError, apply_update


def _notify_user(message: str, error: bool = False) -> None:
    if os.name != "nt":
        return
    try:
        import ctypes
        flags = 0x10 if error else 0x40  # MB_ICONERROR / MB_ICONINFORMATION
        ctypes.WinDLL("user32", use_last_error=True).MessageBoxW(
            None, message, "Cloud Agent — обновление", flags | 0x00040000,
        )
    except Exception:
        pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Cloud Agent independent update installer")
    parser.add_argument("--apply", action="store_true", help="Install a previously verified update archive")
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--parent-pid", type=int, required=True)
    parser.add_argument("--restart-mode", choices=("exe", "python"), required=True)
    parser.add_argument("--python-executable", default="")
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    # A side-effect-free probe used by CI to verify the windowed one-file EXE starts.
    if arguments == ["--self-test"]:
        return 0
    args = build_parser().parse_args(arguments)
    log_path = args.target / "updates" / "updater.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=log_path,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        encoding="utf-8",
    )
    if not args.apply:
        return 2
    try:
        backup = apply_update(
            archive_path=args.archive,
            target_root=args.target,
            expected_sha256=args.sha256,
            version=args.version,
            parent_pid=args.parent_pid,
            restart_mode=args.restart_mode,
            python_executable=args.python_executable or None,
            on_status=lambda message: logging.info("%s", message),
            restart=True,
        )
        logging.info("Update installed successfully; backup at %s", backup)
        _notify_user(
            f"Cloud Agent успешно обновлён до версии {args.version}.\n\n"
            f"Резервная копия предыдущих файлов сохранена в:\n{backup}",
            error=False,
        )
        return 0
    except Exception as exc:
        logging.exception("Update installation failed")
        _notify_user(
            f"Не удалось установить обновление Cloud Agent.\n\n{exc}\n\n"
            f"Журнал обновления: {log_path}",
            error=True,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
