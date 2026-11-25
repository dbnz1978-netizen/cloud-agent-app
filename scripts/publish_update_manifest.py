from __future__ import annotations

import base64
import json
import os
import re
import time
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



def verify_manifest(
    api_path: str,
    expected_document: dict,
    expected_sha: str,
    *,
    attempts: int = 8,
    delay_seconds: float = 1.0,
) -> dict:
    """Wait for GitHub's main-ref Contents read to expose the just-written blob.

    GitHub can briefly return the previous Contents representation immediately
    after a successful PUT. Verify both the returned blob SHA and decoded JSON,
    retrying short-lived read-after-write inconsistencies instead of failing
    an otherwise successful release publication.
    """
    attempts = max(1, min(20, int(attempts)))
    delay = max(0.0, min(5.0, float(delay_seconds)))
    last_issue = "GitHub did not return the newly written manifest."
    for attempt in range(attempts):
        try:
            verified = request(
                "GET",
                api_path,
                params={"ref": "main"},
                headers={"Cache-Control": "no-cache", "Pragma": "no-cache"},
            ).json()
            verified_sha = str(verified.get("sha") or "")
            if expected_sha and verified_sha != expected_sha:
                last_issue = (
                    f"GitHub still serves blob {verified_sha or '<missing>'}; "
                    f"expected {expected_sha}."
                )
            else:
                encoded = str(verified.get("content") or "")
                if str(verified.get("encoding") or "").lower() != "base64" or not encoded.strip():
                    last_issue = "GitHub returned no base64 manifest content yet."
                else:
                    try:
                        actual = json.loads(
                            base64.b64decode(encoded, validate=False).decode("utf-8-sig")
                        )
                    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                        last_issue = f"GitHub returned unreadable manifest content: {exc}"
                    else:
                        if actual == expected_document:
                            return actual
                        last_issue = "GitHub returned the expected blob SHA but its JSON differs from the published manifest."
        except Exception as exc:
            last_issue = f"Could not read the published manifest: {type(exc).__name__}: {exc}"

        if attempt + 1 < attempts and delay:
            time.sleep(delay)

    raise RuntimeError(
        f"The update manifest was written but verification did not match after {attempts} reads. {last_issue}"
    )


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
    current_content = str(current.get("content") or "")
    if str(current.get("encoding") or "").lower() == "base64" and current_content.strip():
        try:
            current_document = json.loads(
                base64.b64decode(current_content, validate=False).decode("utf-8-sig")
            )
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            current_document = None
        if current_document == document:
            current_sha = str(current.get("sha") or "")
            if current_sha:
                verify_manifest(api_path, document, current_sha)
                print(f"Stable update manifest for Cloud Agent {document['latest_version']} is already current and verified.")
                return 0

    encoded = base64.b64encode(payload.encode("utf-8")).decode("ascii")
    write_response = request("PUT", api_path, json={
        "message": f"Publish Cloud Agent update manifest v{document['latest_version']}",
        "content": encoded,
        "sha": current["sha"],
        "branch": "main",
    })
    updated_content = write_response.json().get("content") or {}
    updated_sha = str(updated_content.get("sha") or "")
    if not updated_sha:
        raise RuntimeError("GitHub accepted the update manifest write but did not return its new blob SHA.")

    verify_manifest(api_path, document, updated_sha)
    print(f"Published and verified stable update manifest for Cloud Agent {document['latest_version']}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
