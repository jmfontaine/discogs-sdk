"""Cache backends for cache-validation tests, built per test."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from discogs_sdk import CacheEntry, MemoryCache, ResponseCache, SQLiteCache


class CacheClock:
    """Control only the cache clocks, leaving the event loop clock alone."""

    now = 1000.0

    def time(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return self.now


def seed_legacy_row(cache_dir: Path, key: str, body: bytes, expires_at: float) -> None:
    db = sqlite3.connect(cache_dir / "cache.db")
    try:
        db.execute(
            "CREATE TABLE cache_entries (key TEXT PRIMARY KEY,"
            " expires_at REAL NOT NULL, status INTEGER NOT NULL,"
            " headers TEXT NOT NULL, body BLOB NOT NULL)"
        )
        db.execute(
            "INSERT INTO cache_entries VALUES (?, ?, 200, '{}', ?)",
            (key, expires_at, body),
        )
        db.commit()
    finally:
        db.close()


class NoDeleteCache(ResponseCache):
    """A third-party backend written before ``delete`` existed."""

    def __init__(self) -> None:
        super().__init__(ttl=0)
        self.store: dict[str, CacheEntry] = {}

    def get(self, key: str) -> CacheEntry | None:
        return self.store.get(key)

    def set(
        self, key: str, status_code: int, headers: dict[str, str], body: bytes
    ) -> None:
        self.store[key] = (status_code, headers, body)

    def clear(self) -> None:
        self.store.clear()

    def close(self) -> None:
        pass


class RaisingDeleteCache(NoDeleteCache):
    def delete(self, key: str) -> None:
        raise RuntimeError("backend is down")


def new_cache(kind: str, cache_dir: Path) -> ResponseCache:
    """A new backend: ``"memory"``, ``"sqlite"`` in *cache_dir*, or ``"custom"`` (a
    third-party one whose ``delete`` raises). Only a fresh *cache_dir*, such as
    ``tmp_path``, gives an empty SQLite backend."""
    if kind == "memory":
        return MemoryCache(ttl=600)
    if kind == "sqlite":
        return SQLiteCache(ttl=600, cache_dir=cache_dir)
    if kind == "custom":
        return RaisingDeleteCache()
    raise ValueError(f"unknown cache kind {kind!r}")


def stored_body(cache: ResponseCache, key: str) -> Any:
    """The JSON body *cache* holds under *key*, or ``None`` when it holds none."""
    entry = cache.get(key)
    return None if entry is None else json.loads(entry[2])
