from __future__ import annotations

import argparse
import subprocess
import zipfile
from pathlib import Path, PurePosixPath


FORBIDDEN_NAMES = {
    "config.json", "sbx_config.json", ".env",
    "cloud_agent_stats.json", "cloud_agent_control.json",
    "cloud-agent.lock", ".deepseekchat_service_token", "portable.mode",
}
FORBIDDEN_PREFIXES = (
    "sandbox/python/", "sandbox/libs/", "sandbox/browser/",
    "sandbox/.deepseekchat_service/", "bootstrap/sync_backups/",
    "repository_sync/", "jobs/", "updates/", "source-bundle/",
    "data/", "files/", "backups/", "cache/",
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Create a source ZIP from tracked files in the current Git worktree.")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    root = Path.cwd().resolve()
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)

    result = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=root, check=True, capture_output=True,
    )
    paths = sorted({
        item.decode("utf-8")
        for item in result.stdout.split(b"\0") if item
    })
    added = 0
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=8) as archive:
        for raw in paths:
            pure = PurePosixPath(raw)
            normalized = pure.as_posix()
            lower = normalized.lower()
            if any(lower.startswith(prefix) for prefix in FORBIDDEN_PREFIXES):
                continue
            if pure.name.lower() in FORBIDDEN_NAMES:
                continue
            if pure.suffix.lower() in {".pyc", ".pyo", ".pfx", ".p12", ".pem", ".token", ".key"}:
                continue
            if "__pycache__" in pure.parts or normalized.endswith(".gitkeep"):
                continue
            if pure.parts and pure.parts[0] in {".git", ".venv", "dist", "build"}:
                continue
            source = root.joinpath(*pure.parts)
            if not source.is_file():
                continue
            archive.write(source, arcname=normalized)
            added += 1
    if added < 20:
        output.unlink(missing_ok=True)
        raise SystemExit(f"Refusing to create unexpectedly small source package ({added} files).")
    print(f"Created Python source package with {added} tracked files.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
