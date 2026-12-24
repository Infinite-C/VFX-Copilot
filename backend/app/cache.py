"""Content-addressed read-only cache for deterministic tool executions."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from threading import Lock
from typing import Any


@dataclass(frozen=True)
class CacheKey:
    bundle_id: str
    snapshot_digest: str
    policy_digest: str
    action: str
    platform: str | None
    texture: str | None


class ReadOnlyToolCache:
    """Thread-safe LRU cache keyed by bundle, snapshot hash, policy hash, action, and args."""

    def __init__(self, max_entries: int = 256) -> None:
        self._max_entries = max_entries
        self._store: OrderedDict[CacheKey, dict[str, Any]] = OrderedDict()
        self._lock = Lock()
        self._hits = 0
        self._misses = 0

    def get(self, key: CacheKey) -> dict[str, Any] | None:
        with self._lock:
            value = self._store.get(key)
            if value is None:
                self._misses += 1
                return None
            self._hits += 1
            self._store.move_to_end(key)
            # Return shallow copy with deep-immutable-safe JSON roundtrip avoidance
            return value

    def set(self, key: CacheKey, value: dict[str, Any]) -> None:
        with self._lock:
            if key in self._store:
                self._store.move_to_end(key)
            self._store[key] = value
            while len(self._store) > self._max_entries:
                self._store.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()
            self._hits = 0
            self._misses = 0

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "entries": len(self._store),
                "hits": self._hits,
                "misses": self._misses,
            }
