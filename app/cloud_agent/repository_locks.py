from __future__ import annotations

import threading

_registry_guard = threading.Lock()
_repository_locks: dict[tuple[str, str], threading.RLock] = {}


def repository_write_lock(repository: str, branch: str) -> threading.RLock:
    """Return one process-wide lock for mutations to a repository branch."""
    key = (str(repository or "").strip().lower(), str(branch or "main").strip())
    with _registry_guard:
        return _repository_locks.setdefault(key, threading.RLock())
