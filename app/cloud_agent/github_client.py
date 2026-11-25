from __future__ import annotations

import base64
import re
import time
from typing import Any, Callable
from urllib.parse import quote

import requests

API_ROOT = "https://api.github.com"
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class GitHubError(RuntimeError):
    pass


def _safe_repo_path(value: str) -> str:
    path = str(value or "").replace("\\", "/").strip("/")
    parts = path.split("/")
    if not path or any(part in {"", ".", ".."} for part in parts):
        raise ValueError("Invalid repository path")
    if any("\x00" in part for part in parts):
        raise ValueError("Invalid repository path")
    return "/".join(parts)


class GitHubClient:
    """Contents + Git Data API client for one private repository."""

    def __init__(self, token: str, repository: str, branch: str = "main", timeout: int = 35):
        if not token or len(token.strip()) < 20:
            raise ValueError("GitHub token is empty or too short")
        if not _REPO_RE.fullmatch(str(repository or "")):
            raise ValueError("Repository must be owner/name")
        self.token = token.strip()
        self.repository = str(repository)
        self.branch = str(branch or "main").strip()
        self.timeout = max(5, min(120, int(timeout)))
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "OpenAI-Cloud-Agent/1.1",
        })

    def _url(self, path: str = "") -> str:
        """Build a repository-root or Git Data API URL (not Contents API)."""
        suffix = "/" + "/".join(quote(part, safe="") for part in path.strip("/").split("/")) if path else ""
        return f"{API_ROOT}/repos/{self.repository}{suffix}"

    def _contents_url(self, path: str) -> str:
        """Build the GitHub Contents API URL for a repository file/directory.

        Contents endpoints live under /contents/{path}; omitting this segment
        makes both reads and writes fail with a misleading 404.
        """
        safe_path = _safe_repo_path(path)
        suffix = "/".join(quote(part, safe="") for part in safe_path.split("/"))
        return f"{API_ROOT}/repos/{self.repository}/contents/{suffix}"

    def _raise_response(self, response: requests.Response, path: str) -> None:
        if response.status_code == 404:
            raise GitHubError(f"GitHub resource not found: {path or self.repository}")
        if response.status_code >= 400:
            try:
                detail = response.json().get("message", response.text[:500])
            except Exception:
                detail = response.text[:500]
            raise GitHubError(f"GitHub HTTP {response.status_code}: {detail}")

    def _request(self, method: str, path: str = "", **kwargs) -> Any:
        # Repository metadata is at the repository root; Git Data API routes
        # begin with git/; other non-empty paths use the Contents API.
        if not path:
            url = self._url()
        elif path.strip("/").startswith("git/"):
            url = self._url(path)
        else:
            url = self._contents_url(path)
        response = self.session.request(method, url, timeout=self.timeout, **kwargs)
        self._raise_response(response, path)
        if response.status_code == 204 or not response.content:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise GitHubError(f"GitHub returned invalid JSON for {path or self.repository}") from exc

    def verify(self) -> dict:
        repo = self._request("GET")
        if str(repo.get("full_name") or "").lower() != self.repository.lower():
            raise GitHubError("GitHub returned a different repository than configured")
        if repo.get("private") is not True:
            raise GitHubError("Configured Cloud Agent repository must be private")
        permissions = repo.get("permissions") or {}
        return {
            "full_name": repo.get("full_name"),
            "private": bool(repo.get("private")),
            "default_branch": repo.get("default_branch") or self.branch,
            "size_kb": max(0, int(repo.get("size") or 0)),
            "can_read": bool(permissions.get("pull", True)),
            "can_write": bool(permissions.get("push", False)),
        }

    def list_dir(self, path: str) -> list[dict]:
        safe_path = _safe_repo_path(path)
        value = self._request("GET", safe_path, params={"ref": self.branch})
        if value is None:
            return []
        if not isinstance(value, list):
            raise GitHubError(f"Expected a directory at {safe_path}")
        return value

    def read_text(self, path: str) -> tuple[str, str]:
        safe_path = _safe_repo_path(path)
        item = self._request("GET", safe_path, params={"ref": self.branch})
        if item.get("type") != "file":
            raise GitHubError(f"Not a file: {safe_path}")
        encoded = item.get("content") or ""
        if item.get("encoding") != "base64":
            raise GitHubError(f"Unsupported GitHub content encoding for {safe_path}; use read_bytes")
        raw = base64.b64decode(encoded)
        return raw.decode("utf-8"), str(item.get("sha") or "")

    def read_bytes(self, path: str, *, max_bytes: int = 50 * 1024 * 1024, progress: Callable[[int, int], None] | None = None) -> bytes:
        """Download raw content, including binary files, from this private repository."""
        safe_path = _safe_repo_path(path)
        url = self._contents_url(safe_path)
        response = self.session.get(
            url,
            params={"ref": self.branch},
            headers={"Accept": "application/vnd.github.raw+json"},
            timeout=self.timeout,
            stream=True,
        )
        self._raise_response(response, safe_path)
        chunks: list[bytes] = []
        size = 0
        try:
            try:
                content_length = max(0, int(response.headers.get("Content-Length") or 0))
            except (AttributeError, TypeError, ValueError):
                content_length = 0
            if progress is not None:
                progress(0, content_length)
            for chunk in response.iter_content(1024 * 1024):
                if not chunk:
                    continue
                size += len(chunk)
                if size > max_bytes:
                    raise GitHubError(f"Input file exceeds the {max_bytes // (1024 * 1024)} MiB limit: {safe_path}")
                chunks.append(chunk)
                if progress is not None:
                    progress(size, content_length)
        finally:
            response.close()
        return b"".join(chunks)

    def write_text(self, path: str, content: str, message: str, sha: str | None = None) -> dict:
        safe_path = _safe_repo_path(path)
        payload = {
            "message": str(message)[:200],
            "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
            "branch": self.branch,
        }
        if sha:
            payload["sha"] = sha
        return self._request("PUT", safe_path, json=payload)

    @staticmethod
    def _is_missing_content_error(error: Exception) -> bool:
        detail = str(error).casefold()
        return "not found" in detail or "http 404" in detail

    @staticmethod
    def _is_content_write_conflict(error: Exception) -> bool:
        detail = str(error).casefold()
        if "http 409" in detail or "http 404" in detail:
            return True
        return "http 422" in detail and (
            "sha" in detail or "already exists" in detail
        )

    def write_text_if_absent(self, path: str, content: str, message: str, *, max_attempts: int = 4) -> dict:
        """Create a file only when absent; never replace an existing file.

        If another Cloud Agent instance creates it between the read and PUT,
        re-read and accept the winner rather than surfacing GitHub's 422 error.
        """
        safe_path = _safe_repo_path(path)
        attempts = max(1, min(8, int(max_attempts)))
        last_error: Exception | None = None
        for _attempt in range(attempts):
            try:
                _existing, current_sha = self.read_text(safe_path)
                return {"unchanged": True, "content": {"path": safe_path, "sha": current_sha}}
            except GitHubError as exc:
                if not self._is_missing_content_error(exc):
                    raise
            try:
                return self.write_text(safe_path, content, message)
            except GitHubError as exc:
                if not self._is_content_write_conflict(exc):
                    raise
                last_error = exc
        raise GitHubError(
            f"Could not safely create {safe_path} after {attempts} attempts: {last_error}"
        ) from last_error

    def write_text_upsert(self, path: str, content: str, message: str, *, max_attempts: int = 4) -> dict:
        """Create or replace a text file using its current blob SHA.

        The read/write cycle is retried for the Contents API's 409/422 races.
        Identical content is left untouched, avoiding a needless commit.
        """
        safe_path = _safe_repo_path(path)
        attempts = max(1, min(8, int(max_attempts)))
        last_error: Exception | None = None
        for _attempt in range(attempts):
            try:
                current, current_sha = self.read_text(safe_path)
            except GitHubError as exc:
                if not self._is_missing_content_error(exc):
                    raise
                try:
                    return self.write_text(safe_path, content, message)
                except GitHubError as write_exc:
                    if not self._is_content_write_conflict(write_exc):
                        raise
                    last_error = write_exc
                    continue

            if current == content:
                return {"unchanged": True, "content": {"path": safe_path, "sha": current_sha}}
            try:
                return self.write_text(safe_path, content, message, sha=current_sha)
            except GitHubError as write_exc:
                if not self._is_content_write_conflict(write_exc):
                    raise
                last_error = write_exc
        raise GitHubError(
            f"Could not safely create or update {safe_path} after {attempts} attempts: {last_error}"
        ) from last_error

    def write_files(self, files: dict[str, bytes], message: str, *, max_total_bytes: int = 100 * 1024 * 1024, progress: Callable[[int, int, str], None] | None = None) -> dict:
        """Commit multiple binary/text artifacts in a single Git tree update.

        Uses the Git Data API so archives, images and other binary files do not have to
        pass through the Contents API's small-file response format.
        """
        if not files:
            return {"commit": None, "files": []}
        normalized: dict[str, bytes] = {}
        total = 0
        for raw_path, raw_data in files.items():
            path = _safe_repo_path(raw_path)
            data = bytes(raw_data)
            total += len(data)
            if len(data) > 50 * 1024 * 1024:
                raise GitHubError(f"Output file exceeds 50 MiB: {path}")
            if total > max_total_bytes:
                raise GitHubError(f"Total output exceeds {max_total_bytes // (1024 * 1024)} MiB")
            normalized[path] = data

        branch_ref = self.branch
        last_error: Exception | None = None
        for attempt in range(3):
            head = self._request("GET", f"git/ref/heads/{branch_ref}")
            parent_sha = str((head.get("object") or {}).get("sha") or "")
            if not parent_sha:
                raise GitHubError("Could not resolve the current branch commit")
            parent = self._request("GET", f"git/commits/{parent_sha}")
            base_tree = str((parent.get("tree") or {}).get("sha") or "")
            if not base_tree:
                raise GitHubError("Could not resolve the current repository tree")

            tree_items = []
            uploaded_bytes = 0
            for index, (path, data) in enumerate(normalized.items(), start=1):
                blob = self._request("POST", "git/blobs", json={
                    "content": base64.b64encode(data).decode("ascii"),
                    "encoding": "base64",
                })
                tree_items.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})
                uploaded_bytes += len(data)
                if progress is not None:
                    progress(uploaded_bytes, total, f"{index}/{len(normalized)} · {path}")

            # The Git tree, commit and ref update are a final network phase without
            # a meaningful byte total; show it as a phase rather than a fake percent.
            if progress is not None:
                progress(0, 0, "Фиксация Git commit")
            tree = self._request("POST", "git/trees", json={"base_tree": base_tree, "tree": tree_items})
            commit = self._request("POST", "git/commits", json={
                "message": str(message)[:200], "tree": tree["sha"], "parents": [parent_sha],
            })
            try:
                self._request("PATCH", f"git/refs/heads/{branch_ref}", json={"sha": commit["sha"], "force": False})
                if progress is not None:
                    progress(total, total, "Коммит опубликован")
                return {"commit": commit.get("sha"), "files": list(normalized)}
            except GitHubError as exc:
                last_error = exc
                if attempt == 2:
                    raise
        if last_error:
            raise last_error
        raise GitHubError("Could not commit output files")

    def delete(self, path: str, sha: str, message: str) -> dict:
        safe_path = _safe_repo_path(path)
        return self._request("DELETE", safe_path, json={"message": message, "sha": sha, "branch": self.branch})


    def get_branch_head(self) -> str:
        try:
            ref = self._request("GET", f"git/ref/heads/{self.branch}")
        except GitHubError as exc:
            # GitHub repositories created without a README have no branch ref yet.
            # Treat only a genuinely unborn/empty repository as an empty tree; a typo
            # in a branch name on a populated repository must remain an error.
            error_text = str(exc).casefold()
            missing_ref = "not found" in error_text
            empty_repository_response = "git repository is empty" in error_text or "repository is empty" in error_text
            if not (missing_ref or empty_repository_response):
                raise
            repo = self._request("GET")
            if int(repo.get("size") or 0) == 0:
                return ""
            # A missing ref in a non-empty repository can be a branch typo.
            # Likewise, never reinterpret a 409 as an empty repo unless GitHub's
            # repository metadata independently confirms size == 0.
            raise
        sha = str((ref.get("object") or {}).get("sha") or "")
        if not sha:
            raise GitHubError(f"Could not resolve branch HEAD: {self.branch}")
        return sha

    def get_recursive_tree(self) -> tuple[str, dict[str, dict]]:
        """Return the current branch HEAD and a complete path -> tree-entry map."""
        head_sha = self.get_branch_head()
        if not head_sha:
            return "", {}
        commit = self._request("GET", f"git/commits/{head_sha}")
        tree_sha = str((commit.get("tree") or {}).get("sha") or "")
        if not tree_sha:
            raise GitHubError("Could not resolve repository tree")
        tree = self._request("GET", f"git/trees/{tree_sha}", params={"recursive": "1"})
        if tree.get("truncated"):
            raise GitHubError("GitHub returned a truncated repository tree; refusing an incomplete sync")
        entries = {}
        for entry in tree.get("tree") or []:
            path = str(entry.get("path") or "")
            if path:
                entries[path] = entry
        return head_sha, entries

    def commit_tree_changes(
        self, files: dict[str, bytes], delete_paths: list[str], message: str,
        *, expected_head_sha: str | None = None,
    ) -> dict:
        """Atomically add/update/delete paths in one Git tree commit.

        A stale preview is rejected rather than rebasing silently. Callers should
        rebuild the plan from the new branch HEAD before trying again.
        """
        normalized: dict[str, bytes] = {}
        for raw_path, raw_data in files.items():
            path = _safe_repo_path(raw_path)
            normalized[path] = bytes(raw_data)
        deletions = sorted({_safe_repo_path(path) for path in delete_paths} - set(normalized))
        if not normalized and not deletions:
            return {"commit": None, "files": [], "deleted": []}

        head_sha = self.get_branch_head()
        if expected_head_sha is not None and head_sha != expected_head_sha:
            raise GitHubError("Repository branch changed after the sync preview; refresh the plan before publishing")

        # GitHub's Git References API explicitly refuses to create the first
        # branch in an empty repository (HTTP 409), even when a commit object
        # has already been created. Bootstrap the branch with the Contents API,
        # which creates the first file and initial commit in one operation.
        if not head_sha:
            seed_candidates = sorted(path for path in normalized if path != ".cloudagent/manifest.json")
            if not seed_candidates:
                raise GitHubError("Cannot initialize an empty GitHub repository: no workspace file is available for the first commit")
            seed_path = seed_candidates[0]
            seed_data = normalized.pop(seed_path)
            if len(seed_data) > 50 * 1024 * 1024:
                raise GitHubError(f"Sync file exceeds 50 MiB: {seed_path}")
            seed_result = None
            for attempt in range(3):
                try:
                    seed_result = self._request("PUT", seed_path, json={
                        "message": "Initialize Cloud Agent workspace",
                        "content": base64.b64encode(seed_data).decode("ascii"),
                        "branch": self.branch,
                    })
                    break
                except GitHubError as exc:
                    # A second app instance may have initialized the branch in
                    # parallel. Adopt its HEAD and let the normal Git Data flow
                    # publish our complete file set. Otherwise retry transient
                    # HTTP 409 responses while GitHub finishes provisioning.
                    current_head = self.get_branch_head()
                    if current_head:
                        normalized[seed_path] = seed_data
                        head_sha = current_head
                        expected_head_sha = current_head
                        break
                    if "409" not in str(exc) or attempt == 2:
                        raise
                    time.sleep(0.75 * (attempt + 1))
            if seed_result is not None:
                initial_commit = str((seed_result.get("commit") or {}).get("sha") or "")
                if not initial_commit:
                    raise GitHubError("GitHub created the first workspace file but did not return its initial commit SHA")
                if not normalized and not deletions:
                    return {"commit": initial_commit, "files": [seed_path], "deleted": []}
                remainder = self.commit_tree_changes(
                    normalized, deletions, message, expected_head_sha=initial_commit,
                )
                return {
                    "commit": remainder.get("commit") or initial_commit,
                    "files": sorted({seed_path, *remainder.get("files", [])}),
                    "deleted": list(remainder.get("deleted") or []),
                }

        base_tree = ""
        if head_sha:
            parent = self._request("GET", f"git/commits/{head_sha}")
            base_tree = str((parent.get("tree") or {}).get("sha") or "")
            if not base_tree:
                raise GitHubError("Could not resolve repository base tree")

        tree_items = []
        for path, data in sorted(normalized.items()):
            if len(data) > 50 * 1024 * 1024:
                raise GitHubError(f"Sync file exceeds 50 MiB: {path}")
            blob = self._request("POST", "git/blobs", json={
                "content": base64.b64encode(data).decode("ascii"), "encoding": "base64",
            })
            tree_items.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})
        for path in deletions:
            tree_items.append({"path": path, "mode": "100644", "type": "blob", "sha": None})

        tree_payload = {"tree": tree_items}
        if base_tree:
            tree_payload["base_tree"] = base_tree
        tree = self._request("POST", "git/trees", json=tree_payload)
        parents = [head_sha] if head_sha else []
        commit = self._request("POST", "git/commits", json={
            "message": str(message)[:200], "tree": tree["sha"], "parents": parents,
        })
        if head_sha:
            # force=false prevents overwriting a concurrent branch update. GitHub rejects
            # a non-fast-forward update; the caller then previews again against new HEAD.
            self._request("PATCH", f"git/refs/heads/{self.branch}", json={
                "sha": commit["sha"], "force": False,
            })
        else:
            # Creating the first reference in an empty GitHub repository is
            # rejected by GitHub; the Contents API bootstrap above must create it.
            raise GitHubError("Cannot create a Git reference in an empty repository; initialize the first file through the Contents API")
        return {"commit": commit.get("sha"), "files": sorted(normalized), "deleted": deletions}

    @staticmethod
    def create_private_repository(token: str, name: str, description: str = '') -> dict:
        if not token or len(str(token).strip()) < 20: raise ValueError('GitHub token is empty or too short')
        slug = str(name or '').strip()
        if not re.fullmatch(r'[A-Za-z0-9_.-]{1,100}', slug): raise ValueError('Invalid repository name')
        session = requests.Session()
        session.headers.update({'Authorization': f'Bearer {str(token).strip()}', 'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28', 'User-Agent': 'OpenAI-Cloud-Agent/1.2'})
        try:
            response = session.post(f'{API_ROOT}/user/repos', json={'name': slug, 'description': str(description or '')[:350], 'private': True, 'auto_init': True}, timeout=35)
            if response.status_code >= 400:
                try: detail = response.json().get('message', response.text[:500])
                except Exception: detail = response.text[:500]
                raise GitHubError(f'GitHub HTTP {response.status_code}: {detail}')
            data = response.json()
            if data.get('private') is not True or not data.get('full_name') or not data.get('id'): raise GitHubError('GitHub did not confirm private repository creation')
            return {'repository': str(data['full_name']), 'repository_id': int(data['id']), 'owner': str((data.get('owner') or {}).get('login') or ''), 'default_branch': str(data.get('default_branch') or 'main'), 'private': True}
        finally: session.close()

    @staticmethod
    def delete_app_created_repository(token: str, repository: str, expected_repository_id: int, expected_owner: str) -> None:
        if not token or len(str(token).strip()) < 20: raise ValueError('GitHub token is empty or too short')
        if not _REPO_RE.fullmatch(str(repository or '')): raise ValueError('Repository must be owner/name')
        if not int(expected_repository_id or 0) or not str(expected_owner or '').strip(): raise ValueError('Missing app-created repository identity; refusing deletion')
        session = requests.Session()
        session.headers.update({'Authorization': f'Bearer {str(token).strip()}', 'Accept': 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28', 'User-Agent': 'OpenAI-Cloud-Agent/1.2'})
        try:
            response = session.get(f'{API_ROOT}/repos/{repository}', timeout=35)
            if response.status_code >= 400: raise GitHubError(f'Cannot verify repository before deletion (HTTP {response.status_code})')
            data = response.json()
            if int(data.get('id') or 0) != int(expected_repository_id): raise GitHubError('Repository ID mismatch; deletion cancelled')
            if data.get('private') is not True: raise GitHubError('Repository is not private; deletion cancelled')
            if str((data.get('owner') or {}).get('login') or '').casefold() != str(expected_owner).casefold(): raise GitHubError('Repository owner mismatch; deletion cancelled')
            response = session.delete(f'{API_ROOT}/repos/{repository}', timeout=35)
            if response.status_code != 204:
                try: detail = response.json().get('message', response.text[:500])
                except Exception: detail = response.text[:500]
                raise GitHubError(f'GitHub HTTP {response.status_code}: {detail}')
        finally: session.close()

    def close(self) -> None:
        self.session.close()
