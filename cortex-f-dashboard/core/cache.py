"""Bounded LRU/TTL cache with concurrent in-flight request coalescing."""
from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from typing import Any, Awaitable, Callable


class BoundedTTLCache:
    """Memory-bounded LRU+TTL cache that deduplicates concurrent identical fetches."""

    def __init__(self, max_entries: int = 128, default_ttl: float = 600.0) -> None:
        self.max_entries = max(8, max_entries)
        self.default_ttl = float(default_ttl)
        self._store: OrderedDict[str, tuple[float, float, Any]] = OrderedDict()
        self._inflight: dict[str, asyncio.Task] = {}

    def _prune_expired(self, now: float) -> None:
        expired = [k for k, (ts, ttl, _) in self._store.items() if (now - ts) >= ttl]
        for k in expired:
            self._store.pop(k, None)

    def get(self, key: str, max_age: float | None = None) -> Any | None:
        item = self._store.get(key)
        if item is None:
            return None
        ts, ttl, val = item
        effective_ttl = ttl if max_age is None else min(ttl, float(max_age))
        if (time.time() - ts) >= effective_ttl:
            self._store.pop(key, None)
            return None
        self._store.move_to_end(key)
        return val

    def set(self, key: str, val: Any, ttl: float | None = None) -> None:
        now = time.time()
        self._prune_expired(now)
        self._store[key] = (now, self.default_ttl if ttl is None else float(ttl), val)
        self._store.move_to_end(key)
        while len(self._store) > self.max_entries:
            self._store.popitem(last=False)

    def delete(self, key: str) -> None:
        self._store.pop(key, None)

    def delete_prefix(self, prefix: str) -> int:
        keys = [k for k in self._store if k.startswith(prefix)]
        for k in keys:
            self._store.pop(k, None)
        return len(keys)

    def clear(self) -> None:
        self._store.clear()

    def stats(self) -> dict[str, int]:
        self._prune_expired(time.time())
        return {
            "entries": len(self._store),
            "maxEntries": self.max_entries,
            "inflight": len(self._inflight),
        }

    async def coalesce(
        self,
        key: str,
        loader: Callable[[], Awaitable[Any]],
        *,
        ttl: float | None = None,
        refresh: bool = False,
        should_cache: Callable[[Any], bool] | None = None,
    ) -> tuple[Any, bool]:
        """Return (value, from_cache). Concurrent misses on the same key share one task."""
        if not refresh:
            cached = self.get(key, max_age=ttl)
            if cached is not None:
                return cached, True

        flight_key = f"{key}:refresh" if refresh else key
        task = self._inflight.get(flight_key)
        created = False
        if task is None or task.done():
            task = asyncio.create_task(loader())
            self._inflight[flight_key] = task
            created = True

        try:
            result = await asyncio.shield(task)
        finally:
            if created and self._inflight.get(flight_key) is task:
                self._inflight.pop(flight_key, None)

        if created:
            ok_to_cache = True if should_cache is None else bool(should_cache(result))
            if ok_to_cache:
                self.set(key, result, ttl=ttl)
        return result, False
