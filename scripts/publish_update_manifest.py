from __future__ import annotations

import base64
import json
import os
import re

import requests

API = "https://api.github.com"
REPO = os.environ.get("GITHUB_REPOSITORY", "dbnz1978-netizen/cloud-agent-app")
TOKEN = os.environ["GITHUB_TOKEN"]
VERSION_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")


def request(method: str, url: str, **kwargs):
    headers = kwargs.pop("headers", {})
    headers.update({
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "CloudAgent-Release-Publisher/1.0",
    })
    response = requests.request(method, url, headers=headers, timeout=(10, 90), **kwargs)
    if response.status_code >= 400:
        raise RuntimeError(f"GitHub API HTTP {response.status_code}: {response.text[:500]}")
    return response


def main() -> int:
    event_path = os.environ["GITHUB_EVENT_PATH"]
    with open(event_path, "r", encoding="utf-8") as stream:
        event = json.load(stream)

    release = event.get("release") or {}
    tag = str(release.get("tag_name") or "")
    match = VERSION_RE.fullmatch(tag)
    if not match or release.get("draft") or release.get("prerelease"):
        raise SystemExit("Only a published stable vX.Y.Z release can update the stable manifest.")
    version = ".".join(match.groups())

    assets = {str(item.get("name")): item for item in release.get("assets", [])}
    required_names = {
        "python": f"CloudAgent_Python_Source_v{version}.zip",
        "windows-x64": f"CloudAgent_Windows_x64_v{version}.zip",
        "updater": "CloudAgentUpdater.exe",
        "checksums": "SHA256SUMS.txt",
    }
    missing = [name for name in required_names.values() if name not in assets]
    if missing:
        raise SystemExit("Release is missing required assets: " + ", ".join(missing))

    checksum_asset = assets[required_names["checksums"]]
    checksum_response = request(
        "GET",
        f"{API}/repos/{REPO}/releases/assets/{checksum_asset['id']}",
        headers={"Accept": "application/octet-stream"},
    )
    checksum_text = checksum_response.content.decode("utf-8-sig")
    checksums: dict[str, str] = {}
    for line in checksum_text.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
            checksums[parts[1].lstrip("* ")] = parts[0].lower()

    packages = {}
    for kind in ("python", "windows-x64", "updater"):
        filename = required_names[kind]
        asset = assets[filename]
        digest = checksums.get(filename)
        if not digest:
            raise SystemExit(f"SHA-256 checksum is missing for release asset {filename}.")
        size = int(asset.get("size") or 0)
        if size <= 0:
            raise SystemExit(f"Release asset has invalid size: {filename}.")
        packages[kind] = {
            "asset_id": int(asset["id"]),
            "filename": filename,
            "size_bytes": size,
            "sha256": digest,
        }

    document = {
        "schema": "cloud-agent-update-manifest/v2",
        "product": "CloudAgent",
        "channel": "stable",
        "latest_version": version,
        "minimum_updater_version": "1.0.0",
        "published_at": str(release.get("published_at") or ""),
        "release_notes": str(release.get("body") or "")[:20000],
        "release_url": str(release.get("html_url") or ""),
        "packages": packages,
    }
    payload = json.dumps(document, ensure_ascii=False, sort_keys=True, indent=2) + "\n"

    api_path = f"{API}/repos/{REPO}/contents/updater/update_manifest.json"
    current = request("GET", api_path, params={"ref": "main"}).json()
    encoded = base64.b64encode(payload.encode("utf-8")).decode("ascii")
    request("PUT", api_path, json={
        "message": f"Publish Cloud Agent update manifest v{version}",
        "content": encoded,
        "sha": current["sha"],
        "branch": "main",
    })
    print(f"Published stable update manifest for Cloud Agent {version}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
