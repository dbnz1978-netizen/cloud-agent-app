from __future__ import annotations

import base64
import json
import os
import re
from pathlib import Path

import requests

API = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
REPO = os.environ.get("GITHUB_REPOSITORY", "dbnz1978-netizen/cloud-agent-app")
TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
VERSION_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")


def request(method: str, url: str, **kwargs):
    if not TOKEN:
        raise RuntimeError("GITHUB_TOKEN is required to publish the update manifest.")
    headers = {
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "CloudAgent-Release-Publisher/2.0",
    }
    headers.update(kwargs.pop("headers", {}))
    response = requests.request(method, url, headers=headers, timeout=(10, 90), **kwargs)
    if response.status_code >= 400:
        raise RuntimeError(f"GitHub API HTTP {response.status_code}: {response.text[:500]}")
    return response


def build_manifest(release: dict, checksum_text: str, release_notes: str) -> dict:
    tag = str(release.get("tag_name") or "")
    match = VERSION_RE.fullmatch(tag)
    if not match or release.get("draft") or release.get("prerelease"):
        raise ValueError("Only a published stable vX.Y.Z release can update the stable manifest.")
    version = ".".join(match.groups())
    minimum_version = os.environ.get("CLOUD_AGENT_MINIMUM_VERSION", version).strip()
    minimum_match = re.fullmatch(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)", minimum_version)
    if not minimum_match:
        raise ValueError("CLOUD_AGENT_MINIMUM_VERSION must use X.Y.Z format.")
    if tuple(int(part) for part in minimum_match.groups()) > tuple(int(part) for part in match.groups()):
        raise ValueError("CLOUD_AGENT_MINIMUM_VERSION cannot be newer than the release version.")

    assets = {
        str(item.get("name")): item
        for item in release.get("assets", [])
        if isinstance(item, dict)
    }
    required_names = {
        "python": f"CloudAgent_Python_Source_v{version}.zip",
        "windows-x64": f"CloudAgent_Windows_x64_v{version}.zip",
        "updater": "CloudAgentUpdater.exe",
        "checksums": "SHA256SUMS.txt",
    }
    missing = [name for name in required_names.values() if name not in assets]
    if missing:
        raise ValueError("Release is missing required assets: " + ", ".join(missing))

    checksums: dict[str, str] = {}
    for line in checksum_text.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        digest = parts[0].lower()
        filename = parts[1].lstrip("* ").strip()
        if re.fullmatch(r"[0-9a-f]{64}", digest):
            checksums[filename] = digest

    packages = {}
    for kind in ("python", "windows-x64", "updater"):
        filename = required_names[kind]
        asset = assets[filename]
        digest = checksums.get(filename)
        if not digest:
            raise ValueError(f"SHA-256 checksum is missing for release asset {filename}.")
        size = int(asset.get("size") or 0)
        asset_id = int(asset.get("id") or 0)
        if size <= 0 or asset_id <= 0:
            raise ValueError(f"Release asset has invalid ID or size: {filename}.")
        packages[kind] = {
            "asset_id": asset_id,
            "filename": filename,
            "size_bytes": size,
            "sha256": digest,
        }

    return {
        "schema": "cloud-agent-update-manifest/v2",
        "product": "CloudAgent",
        "channel": "stable",
        "latest_version": version,
        "minimum_updater_version": "1.0.0",
        "minimum_version": minimum_version,
        "published_at": str(release.get("published_at") or ""),
        "release_notes": str(release_notes or "").strip()[:20000],
        "release_url": "",
        "packages": packages,
    }


def _release_tag() -> str:
    tag = os.environ.get("RELEASE_TAG", "").strip()
    if tag:
        return tag
    event_path = os.environ.get("GITHUB_EVENT_PATH", "").strip()
    if event_path:
        event = json.loads(Path(event_path).read_text(encoding="utf-8"))
        return str((event.get("release") or {}).get("tag_name") or "")
    return ""


def main() -> int:
    tag = _release_tag()
    if not VERSION_RE.fullmatch(tag):
        raise SystemExit("RELEASE_TAG must use stable vX.Y.Z format.")

    release_api = f"{API}/repos/{REPO}/releases/tags/{tag}"
    release = request("GET", release_api).json()
    if str(release.get("tag_name") or "") != tag:
        raise SystemExit("GitHub returned a different release tag.")

    notes_path = Path("release_notes") / f"{tag}.md"
    if not notes_path.is_file():
        raise SystemExit(f"Curated release notes are missing: {notes_path}")
    release_notes = notes_path.read_text(encoding="utf-8").strip()
    if not release_notes:
        raise SystemExit(f"Curated release notes are empty: {notes_path}")

    assets = {
        str(item.get("name")): item
        for item in release.get("assets", [])
        if isinstance(item, dict)
    }
    checksum_asset = assets.get("SHA256SUMS.txt")
    if not checksum_asset:
        raise SystemExit("Release is missing required asset: SHA256SUMS.txt.")

    checksum_response = request(
        "GET",
        f"{API}/repos/{REPO}/releases/assets/{int(checksum_asset['id'])}",
        headers={"Accept": "application/octet-stream"},
    )
    checksum_text = checksum_response.content.decode("utf-8-sig")
    try:
        document = build_manifest(release, checksum_text, release_notes)
    except (TypeError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc

    payload = json.dumps(document, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    api_path = f"{API}/repos/{REPO}/contents/updater/update_manifest.json"
    current = request("GET", api_path, params={"ref": "main"}).json()
    encoded = base64.b64encode(payload.encode("utf-8")).decode("ascii")
    request("PUT", api_path, json={
        "message": f"Publish Cloud Agent update manifest v{document['latest_version']}",
        "content": encoded,
        "sha": current["sha"],
        "branch": "main",
    })

    verified = request("GET", api_path, params={"ref": "main"}).json()
    written = base64.b64decode(verified.get("content", ""), validate=False).decode("utf-8")
    if json.loads(written) != document:
        raise RuntimeError("The update manifest was written but verification did not match.")
    print(f"Published and verified stable update manifest for Cloud Agent {document['latest_version']}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
