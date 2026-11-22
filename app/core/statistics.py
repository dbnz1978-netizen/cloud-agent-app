from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

from .paths import STATS_PATH

_COUNTERS = ("accepted", "sent", "errors")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class AgentStatistics:
    """Atomic, persistent totals for accepted jobs, published results and errors."""

    def __init__(self, path: Path = STATS_PATH):
        self.path = Path(path)
        self._lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self._write({name: 0 for name in _COUNTERS} | {"updated_at": _now()})

    def _read(self) -> dict:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            raw = {}
        result = {name: 0 for name in _COUNTERS}
        if isinstance(raw, dict):
            for name in _COUNTERS:
                try:
                    result[name] = max(0, int(raw.get(name, 0)))
                except (TypeError, ValueError):
                    result[name] = 0
            result["updated_at"] = str(raw.get("updated_at") or "")
        return result

    def _write(self, data: dict) -> None:
        fd, temporary = tempfile.mkstemp(prefix="cloud-agent-stats-", suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass

    def increment(self, *, accepted: int = 0, sent: int = 0, errors: int = 0) -> dict:
        deltas = {"accepted": accepted, "sent": sent, "errors": errors}
        with self._lock:
            data = self._read()
            for name, amount in deltas.items():
                data[name] = max(0, int(data[name]) + int(amount))
            data["updated_at"] = _now()
            self._write(data)
            return dict(data)

    def reset(self) -> dict:
        """Reset counters atomically without touching logs, jobs or settings."""
        with self._lock:
            data = {name: 0 for name in _COUNTERS} | {"updated_at": _now()}
            self._write(data)
            return dict(data)

    def snapshot(self) -> dict:
        with self._lock:
            return self._read()
