from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath


EXPECTED_SCHEMA = "dch-site-handler-package/v1"
EXPECTED_FILES = {"dch-updater.php", "handler.php", "handler_security.php"}


def validate_bundle(root: Path) -> dict:
    root = Path(root).resolve()
    manifest_path = root / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot read component manifest {manifest_path}: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("schema") != EXPECTED_SCHEMA:
        raise ValueError("Unsupported DCH component package manifest schema.")
    files = manifest.get("files")
    if not isinstance(files, dict) or set(files) != EXPECTED_FILES:
        raise ValueError("Manifest must describe exactly the three managed PHP files.")
    versions = (
        str(manifest.get("handler_version") or ""),
        str(manifest.get("updater_version") or ""),
    )
    for version in versions:
        parts = version.split(".")
        if len(parts) != 3 or any(not part.isdigit() for part in parts):
            raise ValueError(f"Invalid semantic component version: {version!r}")

    validated = {}
    for name, entry in files.items():
        if not isinstance(entry, dict):
            raise ValueError(f"Manifest entry for {name} is invalid.")
        relative = PurePosixPath(str(entry.get("path") or ""))
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            raise ValueError(f"Unsafe package path for {name}: {relative}")
        target = (root / Path(*relative.parts)).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise ValueError(f"Required bundled file is missing or outside package: {name}")
        actual = hashlib.sha256(target.read_bytes()).hexdigest()
        expected = str(entry.get("sha256") or "").lower()
        if len(expected) != 64 or actual != expected:
            raise ValueError(f"SHA-256 mismatch for bundled component: {name}")
        validated[name] = {"path": relative.as_posix(), "sha256": actual}
    return {
        "handler_version": versions[0],
        "updater_version": versions[1],
        "files": validated,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify the bundled DCH PHP components and SHA-256 manifest.")
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    result = validate_bundle(args.root)
    print(
        "DCH component bundle verified: "
        f"handler {result['handler_version']}, updater {result['updater_version']}, "
        f"{len(result['files'])} PHP files."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
