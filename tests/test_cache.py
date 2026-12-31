"""Unit tests for cache backends (MemoryCache and SQLiteCache)."""

from __future__ import annotations

import copy
import functools
import gc
import logging
import math
import os
import pickle
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import warnings
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

import discogs_sdk
from discogs_sdk import (
    CacheEntry,
    CacheError,
    MemoryCache,
    ResponseCache,
    SQLiteCache,
    _cache,
)
from tests.conftest import exclusive_lock
from tests.doubles.caches import seed_legacy_row


class TestPublicExports:
    NAMES = ("ResponseCache", "MemoryCache", "SQLiteCache", "CacheEntry")

    def test_cache_types_are_listed_in_all(self):
        assert set(self.NAMES) <= set(discogs_sdk.__all__)

    @pytest.mark.parametrize("name", NAMES)
    def test_public_name_is_the_private_object(self, name):
        assert getattr(discogs_sdk, name) is getattr(_cache, name)


class TestMemoryCache:
    def test_set_get_roundtrip(self):
        cache = MemoryCache(ttl=60)
        cache.set(
            "GET:http://x/1", 200, {"content-type": "application/json"}, b'{"id":1}'
        )
        result = cache.get("GET:http://x/1")
        assert result == (200, {"content-type": "application/json"}, b'{"id":1}')

    def test_miss_returns_none(self):
        cache = MemoryCache(ttl=60)
        assert cache.get("GET:http://x/missing") is None

    def test_entry_is_fresh_before_ttl_and_expired_at_it(self):
        cache = MemoryCache(ttl=10)
        with patch("discogs_sdk._cache.time.monotonic", return_value=1000.0):
            cache.set("GET:http://x/1", 200, {}, b"ok")
        just_before = math.nextafter(1010.0, 0)
        with patch("discogs_sdk._cache.time.monotonic", return_value=just_before):
            assert cache.get("GET:http://x/1") == (200, {}, b"ok")
        with patch("discogs_sdk._cache.time.monotonic", return_value=1010.0):
            assert cache.get("GET:http://x/1") is None

    def test_clear_removes_all(self):
        cache = MemoryCache(ttl=60)
        cache.set("GET:http://x/1", 200, {}, b"a")
        cache.set("GET:http://x/2", 200, {}, b"b")
        cache.clear()
        assert cache.get("GET:http://x/1") is None
        assert cache.get("GET:http://x/2") is None

    def test_close_is_noop(self):
        cache = MemoryCache(ttl=60)
        cache.set("GET:http://x/1", 200, {}, b"a")
        cache.close()  # should not raise


class TestSQLiteCacheMalformedRows:
    """A row that holds no usable entry is logged, dropped and missed."""

    @pytest.mark.parametrize(
        ("column", "expression", "value"),
        [
            ("headers", "?", "{not json"),
            ("headers", "?", "[]"),
            ("headers", "?", '{"content-type": 1}'),
            ("headers", "?", "[" * 100_000),
            ("headers", "?", b'{"content-type": "application/json"}'),
            ("headers", "CAST(? AS TEXT)", b"\xff"),
            ("headers", "CAST(? AS TEXT)", b'{"etag": "\xed\xa0\x80"}'),
            ("headers", "?", '{"etag": "\u00e9"}'),
            ("body", "?", '{"id": 1}'),
            ("body", "CAST(? AS TEXT)", b"\xff"),
            ("status", "?", "OK"),
            ("status", "CAST(? AS TEXT)", b"\xff"),
            ("expires_at", "?", "never"),
        ],
        ids=[
            "headers-not-json",
            "headers-not-a-mapping",
            "header-not-a-string",
            "headers-nested-too-deep",
            "headers-as-blob",
            "headers-not-utf8-text",
            "header-with-a-lone-surrogate",
            "header-not-ascii",
            "body-as-text",
            "body-not-utf8-text",
            "status-not-a-number",
            "status-not-utf8-text",
            "expiry-not-a-number",
        ],
    )
    def test_malformed_row_is_a_logged_miss_and_dropped(
        self, tmp_path, caplog, column, expression, value
    ):
        caplog.set_level(logging.WARNING, logger="discogs_sdk")
        cache = SQLiteCache(ttl=60, cache_dir=tmp_path)
        cache.set("GET:http://x/1", 200, {"content-type": "application/json"}, b"{}")
        cache.set("GET:http://x/2", 200, {}, b"ok")
        with sqlite3.connect(tmp_path / "cache.db") as db:
            db.execute(
                f"UPDATE cache_entries SET {column} = {expression} WHERE key = ?",
                (value, "GET:http://x/1"),
            )
        db.close()
        for _ in range(2):
            assert cache.get("GET:http://x/1") is None
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "malformed" in warnings[0].getMessage()
        with sqlite3.connect(tmp_path / "cache.db") as db:
            keys = [row[0] for row in db.execute("SELECT key FROM cache_entries")]
        db.close()
        assert keys == ["GET:http://x/2"]
        assert cache.get("GET:http://x/2") == (200, {}, b"ok")
        cache.close()

    def test_row_replaced_before_the_drop_is_kept(self, tmp_path, caplog, monkeypatch):
        caplog.set_level(logging.WARNING, logger="discogs_sdk")
        cache = SQLiteCache(ttl=60, cache_dir=tmp_path)
        cache.set("GET:http://x/1", 200, {}, b"old")
        with sqlite3.connect(tmp_path / "cache.db") as db:
            db.execute("UPDATE cache_entries SET headers = '{not json'")
        db.close()
        decode_row = _cache._decode_row
        replaced = False

        def replace_first(*row):
            # Another cache on the file stores a fresh entry between the read
            # that found the malformed row and the drop.
            nonlocal replaced
            if not replaced:
                replaced = True
                other = SQLiteCache(ttl=60, cache_dir=tmp_path)
                other.set("GET:http://x/1", 200, {}, b"fresh")
                other.close()
            return decode_row(*row)

        monkeypatch.setattr(_cache, "_decode_row", replace_first)
        assert cache.get("GET:http://x/1") == (200, {}, b"fresh")
        assert not any(r.levelno == logging.WARNING for r in caplog.records)
        cache.close()

    def test_utf16_database_serves_valid_rows(self, tmp_path):
        with sqlite3.connect(tmp_path / "cache.db") as db:
            db.execute("PRAGMA encoding = 'UTF-16le'")
            db.execute("CREATE TABLE placeholder (x)")
        db.close()
        cache = SQLiteCache(ttl=60, cache_dir=tmp_path)
        cache.set("GET:http://x/1", 200, {"content-type": "application/json"}, b"{}")
        assert cache.get("GET:http://x/1") == (
            200,
            {"content-type": "application/json"},
            b"{}",
        )
        cache.close()


class TestSQLiteCache:
    def test_set_get_roundtrip(self, tmp_path):
        cache = SQLiteCache(ttl=60, cache_dir=tmp_path)
        cache.set(
            "GET:http://x/1", 200, {"content-type": "application/json"}, b'{"id":1}'
        )
        result = cache.get("GET:http://x/1")
        assert result is not None
        status, headers, body = result
        assert status == 200
        assert headers == {"content-type": "application/json"}
        assert body == b'{"id":1}'
        cache.close()

    def test_another_writer_upgrades_the_table_before_the_write_lock(
        self, tmp_path, cache_clock, monkeypatch
    ):
        seed_legacy_row(tmp_path, "old", b"legacy", cache_clock.now + 600)
        cache = _opened(tmp_path)
        other = _opened(tmp_path)
        check = cache._check_storage_time

        def check_then_upgrade(db):
            has_column = check(db)
            if not has_column:
                other.set("first", 200, {}, b"a")
            return has_column

        monkeypatch.setattr(cache, "_check_storage_time", check_then_upgrade)
        try:
            cache.set("second", 200, {}, b"b")
            assert cache.get_with_age("old") == ((200, {}, b"legacy"), None)
            assert cache.get_with_age("first") == ((200, {}, b"a"), 0)
            assert other.get_with_age("second") == ((200, {}, b"b"), 0)
        finally:
            other.close()
            cache.close()

    def test_miss_returns_none(self, tmp_path):
        cache = SQLiteCache(ttl=60, cache_dir=tmp_path)
        assert cache.get("GET:http://x/missing") is None
        cache.close()

    def test_entry_is_fresh_before_ttl_and_expired_at_it(self, tmp_path):
        cache = SQLiteCache(ttl=10, cache_dir=tmp_path)
        with patch("discogs_sdk._cache.time.time", return_value=1000.0):
            cache.set("GET:http://x/1", 200, {}, b"ok")
        just_before = math.nextafter(1010.0, 0)
        with patch("discogs_sdk._cache.time.time", return_value=just_before):
            assert cache.get("GET:http://x/1") == (200, {}, b"ok")
        with patch("discogs_sdk._cache.time.time", return_value=1010.0):
            assert cache.get("GET:http://x/1") is None
        cache.close()

    def test_clear_removes_all(self, tmp_path):
        cache = SQLiteCache(ttl=60, cache_dir=tmp_path)
        cache.set("GET:http://x/1", 200, {}, b"a")
        cache.set("GET:http://x/2", 200, {}, b"b")
        cache.clear()
        assert cache.get("GET:http://x/1") is None
        assert cache.get("GET:http://x/2") is None
        cache.close()

    def test_creates_cache_dir_on_first_use(self, tmp_path):
        nested = tmp_path / "a" / "b" / "c"
        cache = SQLiteCache(ttl=60, cache_dir=nested)
        assert not (tmp_path / "a").exists()
        cache.open()
        assert nested.is_dir()
        cache.close()

    def test_data_persists_across_close_reopen(self, tmp_path):
        cache = SQLiteCache(ttl=60, cache_dir=tmp_path)
        cache.set("GET:http://x/1", 200, {"k": "v"}, b"data")
        cache.close()

        # Reopen the same database
        cache2 = SQLiteCache(ttl=60, cache_dir=tmp_path)
        result = cache2.get("GET:http://x/1")
        assert result is not None
        assert result == (200, {"k": "v"}, b"data")
        cache2.close()

    def test_expired_entry_deleted_on_get(self, tmp_path):
        """Expired rows are lazily deleted on get()."""
        cache = SQLiteCache(ttl=1, cache_dir=tmp_path)
        # Insert with a past expiry by patching time.time
        with patch("discogs_sdk._cache.time.time", return_value=1000.0):
            cache.set("GET:http://x/1", 200, {}, b"old")
        # Now time is past expiry (1000 + 1 = 1001)
        with patch("discogs_sdk._cache.time.time", return_value=1002.0):
            assert cache.get("GET:http://x/1") is None
        # Row should be gone from the database
        assert cache._db is not None
        row = cache._db.execute("SELECT count(*) FROM cache_entries").fetchone()
        assert row[0] == 0
        cache.close()


def _fill(cache: MemoryCache | SQLiteCache, start: int, count: int) -> None:
    for i in range(start, start + count):
        cache.set(f"GET:http://x/{i}", 200, {}, b"x")


def _row_count(cache: SQLiteCache) -> int:
    cache.open()
    assert cache._db is not None
    return cache._db.execute("SELECT COUNT(*) FROM cache_entries").fetchone()[0]


def _entry_count(cache: MemoryCache | SQLiteCache) -> int:
    return len(cache._store) if isinstance(cache, MemoryCache) else _row_count(cache)


@contextmanager
def _clock(now: float) -> Generator[None]:
    """Freeze both clocks the backends read: monotonic (memory) and wall (SQLite)."""
    with (
        patch("discogs_sdk._cache.time.monotonic", return_value=now),
        patch("discogs_sdk._cache.time.time", return_value=now),
    ):
        yield


@pytest.fixture(params=["memory", "sqlite"])
def make_cache(request, tmp_path):
    opened: list[MemoryCache | SQLiteCache] = []

    def make(ttl: float) -> MemoryCache | SQLiteCache:
        cache = (
            MemoryCache(ttl=ttl)
            if request.param == "memory"
            else SQLiteCache(ttl=ttl, cache_dir=tmp_path)
        )
        opened.append(cache)
        return cache

    yield make
    for cache in opened:
        cache.close()


class TestExpirySweep:
    """Expired entries nobody reads again are purged every few writes."""

    def test_unread_expired_entries_are_dropped(self, make_cache):
        cache = make_cache(ttl=10)
        with _clock(1000.0):
            _fill(cache, 0, 150)  # expire at 1010
        with _clock(1015.0):
            _fill(cache, 150, 100)
        # The sweep at the 200th write drops the first 150; the 100 entries
        # written at 1015 remain.
        assert _entry_count(cache) == 100

    def test_fresh_entry_survives_a_sweep(self, make_cache):
        cache = make_cache(ttl=10)
        with _clock(1000.0):
            _fill(cache, 0, 50)  # expire at 1010
        with _clock(1015.0):
            # These writes reach the sweep interval: the first 50 have expired,
            # these expire at 1025.
            _fill(cache, 50, _cache._SWEEP_INTERVAL - 50)
            assert _entry_count(cache) == _cache._SWEEP_INTERVAL - 50
            assert cache.get("GET:http://x/50") == (200, {}, b"x")

    def test_no_sweep_before_the_interval(self, make_cache):
        cache = make_cache(ttl=10)
        with _clock(1000.0):
            _fill(cache, 0, 10)
        with _clock(1015.0):
            _fill(cache, 10, _cache._SWEEP_INTERVAL - 11)
            assert _entry_count(cache) == _cache._SWEEP_INTERVAL - 1

    def test_reopening_purges_expired_rows(self, tmp_path):
        cache = SQLiteCache(ttl=1, cache_dir=tmp_path)
        with patch("discogs_sdk._cache.time.time", return_value=1000.0):
            _fill(cache, 0, 3)
        cache.close()
        reopened = SQLiteCache(ttl=1, cache_dir=tmp_path)
        assert _row_count(reopened) == 0
        reopened.close()

    def test_sweep_uses_the_expires_at_index(self, tmp_path):
        cache = SQLiteCache(ttl=60, cache_dir=tmp_path)
        cache.open()
        assert cache._db is not None
        plan = cache._db.execute(
            f"EXPLAIN QUERY PLAN {_cache._SWEEP_SQL}", (1000.0,)
        ).fetchall()
        assert any("INDEX cache_entries_expires_at" in row[3] for row in plan), plan
        cache.close()

    def test_failed_sweep_keeps_the_store_and_logs(self, tmp_path, caplog):
        cache = SQLiteCache(ttl=60, cache_dir=tmp_path)
        caplog.set_level(logging.WARNING, logger="discogs_sdk")
        with patch.object(_cache, "_SWEEP_SQL", "DELETE FROM no_such_table"):
            _fill(cache, 0, _cache._SWEEP_INTERVAL)
        assert "purge expired entries" in caplog.text
        assert cache._db is not None
        assert not cache._db.in_transaction
        assert _row_count(cache) == _cache._SWEEP_INTERVAL
        cache.close()


class TestSQLiteCacheLazyOpen:
    """Nothing touches the disk until the cache is first used."""

    def test_construction_does_no_io(self, tmp_path):
        SQLiteCache(ttl=60, cache_dir=tmp_path / "cache").close()
        assert not (tmp_path / "cache").exists()

    def test_uncreatable_directory_raises_and_is_retried(self, tmp_path):
        blocker = tmp_path / "file"
        blocker.write_bytes(b"")
        cache = SQLiteCache(ttl=60, cache_dir=blocker / "cache")
        with pytest.raises(CacheError) as exc_info:
            cache.get("GET:http://x/1")
        assert exc_info.value.path == blocker / "cache" / "cache.db"
        assert exc_info.value.operation == "create the cache directory"
        assert isinstance(exc_info.value.__cause__, OSError)
        # Each use tries again, so the cache works once the obstacle is gone.
        blocker.unlink()
        cache.set("GET:http://x/1", 200, {}, b"a")
        assert cache.get("GET:http://x/1") == (200, {}, b"a")
        cache.close()

    def test_failed_connect_raises(self, tmp_path, monkeypatch):
        def refuse(*args, **kwargs):
            raise sqlite3.OperationalError("unable to open database file")

        monkeypatch.setattr(sqlite3, "connect", refuse)
        cache = SQLiteCache(ttl=60, cache_dir=tmp_path)
        with pytest.raises(CacheError) as exc_info:
            cache.open()
        assert exc_info.value.path == tmp_path / "cache.db"
        assert exc_info.value.operation == "open the database"
        assert isinstance(exc_info.value.__cause__, sqlite3.OperationalError)

    def test_concurrent_first_uses_open_once(self, tmp_path, monkeypatch):
        connects = []
        real_connect = sqlite3.connect

        def slow_connect(*args, **kwargs):
            connects.append(args)
            time.sleep(0.05)  # widen the window in which a second open could start
            return real_connect(*args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", slow_connect)
        cache = SQLiteCache(ttl=60, cache_dir=tmp_path)
        barrier = threading.Barrier(8)

        def use(i: int) -> None:
            barrier.wait()
            cache.set(f"GET:http://x/{i}", 200, {}, b"a")

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(use, range(8)))
        assert len(connects) == 1
        assert _row_count(cache) == 8
        cache.close()


class TestSQLiteCacheClosed:
    @pytest.mark.parametrize("opened", [False, True], ids=["unopened", "opened"])
    @pytest.mark.parametrize(
        "call",
        [
            lambda c: c.get("GET:http://x/1"),
            lambda c: c.set("GET:http://x/1", 200, {}, b"a"),
            lambda c: c.clear(),
            lambda c: c.open(),
        ],
        ids=["get", "set", "clear", "open"],
    )
    def test_use_after_close_raises_runtime_error(self, tmp_path, call, opened):
        cache = SQLiteCache(ttl=60, cache_dir=tmp_path)
        if opened:
            cache.open()
        cache.close()
        with pytest.raises(RuntimeError, match="closed"):
            call(cache)

    def test_close_is_idempotent(self, tmp_path):
        cache = SQLiteCache(ttl=60, cache_dir=tmp_path)
        cache.close()
        cache.close()

    def test_use_after_close_raises_runtime_error_under_optimize(self, tmp_path):
        """``python -O`` strips asserts; the closed check must not depend on one."""
        script = (
            "import sys\n"
            "from pathlib import Path\n"
            "from discogs_sdk import SQLiteCache\n"
            "cache = SQLiteCache(ttl=60, cache_dir=Path(sys.argv[1]))\n"
            "cache.close()\n"
            "for call in (lambda: cache.get('k'),"
            " lambda: cache.set('k', 200, {}, b''), cache.clear):\n"
            "    try:\n"
            "        call()\n"
            "    except RuntimeError as exc:\n"
            "        print(type(exc).__name__, exc)\n"
        )
        result = subprocess.run(
            [sys.executable, "-O", "-c", script, str(tmp_path)],
            capture_output=True,
            text=True,
            check=True,
        )
        assert result.stdout.splitlines() == ["RuntimeError SQLiteCache is closed"] * 3


class TestSQLiteCacheErrors:
    """A failing database degrades ``get`` to misses; ``set`` and ``clear`` raise."""

    def test_rollback_failure_does_not_mask_the_store_error(
        self, tmp_path, monkeypatch
    ):
        class BrokenRollback(sqlite3.Connection):
            def rollback(self):
                raise sqlite3.OperationalError("rollback failed")

        monkeypatch.setattr(
            sqlite3,
            "connect",
            functools.partial(sqlite3.connect, factory=BrokenRollback),
        )
        cache = _opened(tmp_path)
        try:
            assert cache._db is not None
            cache._db.execute("PRAGMA query_only=ON")
            with pytest.raises(CacheError, match="readonly database") as exc_info:
                cache.set("key", 200, {}, b"data")
            assert exc_info.value.operation == "store an entry"
        finally:
            cache.close()

    def test_set_while_locked_raises_and_stores_nothing(
        self, tmp_path, fast_sqlite_busy_timeout
    ):
        cache = SQLiteCache(ttl=60, cache_dir=tmp_path)
        with exclusive_lock(tmp_path), pytest.raises(CacheError) as exc_info:
            cache.set("GET:http://x/1", 200, {}, b"a")
        assert exc_info.value.path == tmp_path / "cache.db"
        assert exc_info.value.operation == "store an entry"
        assert "database is locked" in str(exc_info.value)
        assert isinstance(exc_info.value.__cause__, sqlite3.OperationalError)
        # The failed write was rolled back, so this connection holds no lock.
        assert cache._db is not None
        assert not cache._db.in_transaction
        assert cache.get("GET:http://x/1") is None
        cache.set("GET:http://x/1", 200, {}, b"b")
        assert cache.get("GET:http://x/1") == (200, {}, b"b")
        cache.close()

    def test_get_of_expired_entry_while_locked_returns_none(
        self, tmp_path, caplog, fast_sqlite_busy_timeout
    ):
        """An expired hit deletes its row, so even a read needs the write lock."""
        cache = SQLiteCache(ttl=1, cache_dir=tmp_path)
        with patch("discogs_sdk._cache.time.time", return_value=1000.0):
            cache.set("GET:http://x/1", 200, {}, b"old")
        caplog.set_level(logging.WARNING, logger="discogs_sdk")
        with exclusive_lock(tmp_path):
            assert cache.get("GET:http://x/1") is None
            assert cache._db is not None
            assert not cache._db.in_transaction
        assert "database is locked" in caplog.text
        cache.close()

    def test_clear_while_locked_raises_and_keeps_entries(
        self, tmp_path, fast_sqlite_busy_timeout
    ):
        cache = SQLiteCache(ttl=60, cache_dir=tmp_path)
        cache.set("GET:http://x/1", 200, {}, b"a")
        with exclusive_lock(tmp_path), pytest.raises(CacheError) as exc_info:
            cache.clear()
        assert exc_info.value.path == tmp_path / "cache.db"
        assert exc_info.value.operation == "clear the cache"
        assert "database is locked" in str(exc_info.value)
        assert isinstance(exc_info.value.__cause__, sqlite3.OperationalError)
        # The failed purge was rolled back, so this connection holds no lock.
        assert cache._db is not None
        assert not cache._db.in_transaction
        assert cache.get("GET:http://x/1") == (200, {}, b"a")
        cache.close()

    def test_garbage_file_degrades_to_misses(self, tmp_path, caplog):
        (tmp_path / "cache.db").write_bytes(b"this is not a database" * 64)
        with caplog.at_level(logging.WARNING, logger="discogs_sdk"):
            cache = SQLiteCache(ttl=60, cache_dir=tmp_path)
            with pytest.raises(CacheError, match="file is not a database") as exc_info:
                cache.set("GET:http://x/1", 200, {}, b"a")
            assert isinstance(exc_info.value.__cause__, sqlite3.DatabaseError)
            assert cache.get("GET:http://x/1") is None
            with pytest.raises(CacheError, match="file is not a database"):
                cache.clear()
        assert "file is not a database" in caplog.text
        cache.close()


class TestSQLiteCachePragmas:
    def test_uses_wal_and_normal_synchronous(self, tmp_path):
        cache = SQLiteCache(ttl=60, cache_dir=tmp_path)
        cache.open()
        assert cache._db is not None
        assert cache._db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert cache._db.execute("PRAGMA synchronous").fetchone()[0] == 1
        cache.close()

    def test_lock_at_startup_leaves_defaults_and_a_working_cache(
        self, tmp_path, caplog, fast_sqlite_busy_timeout
    ):
        """Without the lock neither WAL nor the table can be set up at first."""
        caplog.set_level(logging.WARNING, logger="discogs_sdk")
        with exclusive_lock(tmp_path):
            cache = SQLiteCache(ttl=60, cache_dir=tmp_path)
            cache.open()
        assert "journal_mode=WAL" in caplog.text
        assert "create the cache table" in caplog.text
        # The table is created by the first operation that gets the lock.
        cache.set("GET:http://x/1", 200, {}, b"a")
        assert cache.get("GET:http://x/1") == (200, {}, b"a")
        assert cache._db is not None
        assert cache._db.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        cache.close()

    def test_declined_wal_is_logged(self, tmp_path, caplog, monkeypatch):
        """Without raising, SQLite answers a mode it cannot use with the old one."""

        class DeclinesWal(sqlite3.Connection):
            def execute(self, sql, *args):
                if sql == "PRAGMA journal_mode=WAL":
                    sql = "PRAGMA journal_mode"
                return super().execute(sql, *args)

        monkeypatch.setattr(
            sqlite3, "connect", functools.partial(sqlite3.connect, factory=DeclinesWal)
        )
        caplog.set_level(logging.WARNING, logger="discogs_sdk")
        cache = SQLiteCache(ttl=60, cache_dir=tmp_path)
        cache.open()
        assert "mode stays delete" in caplog.text
        cache.set("GET:http://x/1", 200, {}, b"a")
        assert cache.get("GET:http://x/1") == (200, {}, b"a")
        cache.close()


@contextmanager
def umask(mask: int) -> Generator[None]:
    previous = os.umask(mask)
    try:
        yield
    finally:
        os.umask(previous)


def mode_of(path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def _opened(cache_dir) -> SQLiteCache:
    """An ``SQLiteCache`` on *cache_dir* that has already opened its database."""
    cache = SQLiteCache(ttl=60, cache_dir=cache_dir)
    cache.open()
    return cache


def _refused(cache_dir, name: str) -> None:
    """Opening *cache_dir* fails on *name* and reports why."""
    with pytest.raises(CacheError, match=name) as exc_info:
        _opened(cache_dir)
    assert exc_info.value.path == cache_dir / "cache.db"
    assert isinstance(exc_info.value.__cause__, PermissionError)
    assert exc_info.value.operation == "vet the database file"


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes and ownership")
class TestSQLiteCachePermissions:
    """The database holds private responses, so only its owner may reach it."""

    def test_created_directories_are_private_even_under_umask_0(self, tmp_path):
        nested = tmp_path / "a" / "b"
        with umask(0):
            cache = _opened(nested)
        assert mode_of(nested) == 0o700
        assert mode_of(tmp_path / "a") == 0o700
        cache.close()

    def test_existing_directory_keeps_its_mode(self, tmp_path):
        tmp_path.chmod(0o755)
        _opened(tmp_path).close()
        assert mode_of(tmp_path) == 0o755

    def test_new_database_is_private_even_under_umask_0(self, tmp_path):
        with umask(0):
            cache = SQLiteCache(ttl=60, cache_dir=tmp_path)
            cache.set("GET:http://x/1", 200, {}, b"a")
            files = sorted(tmp_path.glob("cache.db*"))
            # WAL mode keeps its sidecars around while the connection is open.
            assert [f.name for f in files] == [
                "cache.db",
                "cache.db-shm",
                "cache.db-wal",
            ]
            assert mode_of(tmp_path / "cache.db") == 0o600
            assert all(mode_of(f) & 0o077 == 0 for f in files)
            cache.close()

    def test_world_readable_database_is_tightened(self, tmp_path):
        _opened(tmp_path).close()
        (tmp_path / "cache.db").chmod(0o644)
        cache = _opened(tmp_path)
        assert mode_of(tmp_path / "cache.db") == 0o600
        cache.set("GET:http://x/1", 200, {}, b"a")
        assert cache.get("GET:http://x/1") == (200, {}, b"a")
        cache.close()

    def test_world_readable_sidecar_is_tightened(self, tmp_path):
        _opened(tmp_path).close()
        wal = tmp_path / "cache.db-wal"
        wal.touch()
        wal.chmod(0o644)
        cache = _opened(tmp_path)
        assert mode_of(wal) == 0o600
        cache.close()

    def test_symlinked_database_is_refused(self, tmp_path):
        target = tmp_path / "elsewhere.db"
        target.write_bytes(b"not yours")
        target.chmod(0o644)
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir()
        (cache_dir / "cache.db").symlink_to(target)
        _refused(cache_dir, "cache.db")
        assert target.read_bytes() == b"not yours"
        assert mode_of(target) == 0o644

    def test_symlinked_sidecar_is_refused(self, tmp_path):
        target = tmp_path / "elsewhere"
        target.write_bytes(b"")
        target.chmod(0o644)
        cache_dir = tmp_path / "cache"
        _opened(cache_dir).close()
        (cache_dir / "cache.db-wal").symlink_to(target)
        _refused(cache_dir, "cache.db-wal")
        assert mode_of(target) == 0o644

    @pytest.mark.parametrize(
        "make",
        [
            os.mkdir,
            os.mkfifo,
            # Read-only for its owner, so it takes the read-only open path.
            functools.partial(os.mkfifo, mode=0o444),
        ],
        ids=["directory", "fifo", "read-only-fifo"],
    )
    def test_database_that_is_not_a_regular_file_is_refused(self, tmp_path, make):
        make(tmp_path / "cache.db")
        _refused(tmp_path, "cache.db")

    def test_database_owned_by_someone_else_is_refused(self, tmp_path, monkeypatch):
        _opened(tmp_path).close()
        (tmp_path / "cache.db").chmod(0o644)
        monkeypatch.setattr(os, "geteuid", lambda: os.stat(tmp_path).st_uid + 1)
        _refused(tmp_path, "cache.db")
        # Someone else's file is reported, never chmodded.
        assert mode_of(tmp_path / "cache.db") == 0o644

    def test_vetting_keeps_the_locks_of_an_open_connection(self, tmp_path):
        """Closing any descriptor of a file drops every POSIX lock the process holds
        on it, so vetting must not open a database another connection uses."""
        first = SQLiteCache(ttl=60, cache_dir=tmp_path)
        first.set("GET:http://x/1", 200, {}, b"a")
        _opened(tmp_path).close()
        # A connection that closes believing it is the last one checkpoints and
        # deletes the WAL file that `first` still uses.
        script = (
            "import sqlite3, sys\n"
            "db = sqlite3.connect(sys.argv[1])\n"
            "db.execute('SELECT count(*) FROM cache_entries').fetchall()\n"
            "db.close()\n"
        )
        subprocess.run(
            [sys.executable, "-c", script, str(tmp_path / "cache.db")], check=True
        )
        assert (tmp_path / "cache.db-wal").exists()
        assert first.get("GET:http://x/1") == (200, {}, b"a")
        first.close()

    def test_a_cache_collected_unclosed_is_vetted_again(self, tmp_path):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            _opened(tmp_path)  # dropped without close()
            gc.collect()
        (tmp_path / "cache.db").chmod(0o644)
        _opened(tmp_path).close()
        assert mode_of(tmp_path / "cache.db") == 0o600

    @pytest.mark.skipif(
        os.name == "posix" and os.geteuid() == 0, reason="root ignores file modes"
    )
    def test_store_on_a_read_only_database_raises(self, tmp_path, caplog):
        _opened(tmp_path).close()
        (tmp_path / "cache.db").chmod(0o400)
        cache = SQLiteCache(ttl=60, cache_dir=tmp_path)
        with pytest.raises(CacheError) as exc_info:
            cache.set("GET:http://x/1", 200, {}, b"a")
        assert exc_info.value.path == tmp_path / "cache.db"
        assert exc_info.value.operation == "store an entry"
        assert "readonly database" in str(exc_info.value)
        assert isinstance(exc_info.value.__cause__, sqlite3.Error)
        assert cache._db is not None
        assert not cache._db.in_transaction
        # Reads still degrade to misses rather than raising.
        caplog.set_level(logging.WARNING, logger="discogs_sdk")
        assert cache.get("GET:http://x/1") is None
        cache.close()

    @pytest.mark.skipif(
        os.name == "posix" and os.geteuid() == 0, reason="root ignores file modes"
    )
    def test_read_only_database_without_the_index_still_serves(self, tmp_path):
        """A database written before the expires_at index existed stays readable."""
        seed_legacy_row(tmp_path, "GET:http://x/1", b"a", time.time() + 600)
        (tmp_path / "cache.db").chmod(0o400)
        cache = SQLiteCache(ttl=60, cache_dir=tmp_path)
        assert cache.get("GET:http://x/1") == (200, {}, b"a")
        cache.close()


class _PlainCache(ResponseCache):
    """A custom backend whose state is its default ``__dict__``."""

    def __init__(self, ttl: float = 60) -> None:
        super().__init__(ttl)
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


class _OwnLockCache(_PlainCache):
    """Drops its own lock from its state and makes a new one when restored."""

    def __init__(self, ttl: float = 60) -> None:
        super().__init__(ttl)
        self._lock = threading.Lock()

    def __getstate__(self) -> dict[str, object]:
        state = self.__dict__.copy()
        del state["_lock"]
        return state

    def __setstate__(self, state: dict[str, object]) -> None:
        self.__dict__.update(state)
        self._lock = threading.Lock()


class _ReducingCache(_PlainCache):
    """Rebuilt by its constructor, then given its whole ``__dict__`` back."""

    def __reduce__(self) -> tuple[object, ...]:
        return (type(self), (self._ttl,), self.__dict__.copy())


def _pickle_round_trip(cache: ResponseCache) -> ResponseCache:
    return pickle.loads(pickle.dumps(cache))


class TestCopiedCustomCache:
    """A custom cache that pickles or deep-copies keeps doing so, and the copy,
    a separate cache, gets a clear fence of its own."""

    @pytest.mark.parametrize("cls", [_PlainCache, _OwnLockCache, _ReducingCache])
    @pytest.mark.parametrize(
        "duplicate", [_pickle_round_trip, copy.deepcopy], ids=["pickle", "deepcopy"]
    )
    def test_copy_has_its_own_unlocked_fence(self, cls, duplicate):
        cache = cls()
        cache.set("GET:http://x/1", 200, {}, b"a")
        fence = cache._clear_fence
        # Taken during the copy: the copy must not inherit a held lock.
        with fence.lock:
            duplicate_cache = duplicate(cache)
        assert type(duplicate_cache) is cls
        assert duplicate_cache.get("GET:http://x/1") == (200, {}, b"a")
        assert duplicate_cache._clear_fence is not fence
        assert not duplicate_cache._clear_fence.lock.locked()
        # The copy's fence works: a store goes through, then a clear stops one.
        generation = _cache.clear_generation(duplicate_cache)
        assert _cache.store_unless_cleared(
            duplicate_cache, generation, "GET:http://x/2", 200, {}, b"b"
        )
        _cache.clear_fenced(duplicate_cache)
        assert not _cache.store_unless_cleared(
            duplicate_cache, generation, "GET:http://x/3", 200, {}, b"c"
        )
        assert duplicate_cache.get("GET:http://x/3") is None
        # The original's fence is untouched by the copy's clear.
        assert _cache.clear_generation(cache) == 0


def _assert_clear_stops_store(first: SQLiteCache, second: SQLiteCache) -> None:
    """A clear through a never-opened *first* stops a store noted through *second*."""
    # As a read does: the fence is bound, which opens the cache, then noted.
    assert not _cache.fence_bound(second)
    _cache.bind_fence(second)
    assert _cache.fence_bound(second)
    generation = _cache.clear_generation(second)
    _cache.clear_fenced(first)
    assert not _cache.store_unless_cleared(
        second, generation, "GET:http://x/1", 200, {}, b"a"
    )
    assert second.get("GET:http://x/1") is None
    first.close()
    second.close()


class TestSQLiteCacheSharedFence:
    """SQLite caches on one database file share a clear fence, whatever path
    names it; caches on other files do not."""

    def test_after_fork_new_connections_ignore_parent_locks(self, tmp_path):
        # Run the child callback here, not os.fork() in a threaded test runner.
        # Restore both process-wide objects when the simulated child exits.
        parent = SQLiteCache(ttl=60, cache_dir=tmp_path)
        try:
            _cache.bind_fence(parent)
            with (
                patch.object(_cache, "_SHARED_FENCES", _cache._SHARED_FENCES.copy()),
                patch.object(_cache, "_SHARED_FENCES_LOCK", threading.Lock()),
                _cache._SHARED_FENCES_LOCK,
                parent._clear_fence.lock,
            ):
                _cache._forget_shared_fences()
                # Check before taking either lock so a regression cannot hang.
                assert not _cache._SHARED_FENCES_LOCK.locked()
                child = SQLiteCache(ttl=60, cache_dir=tmp_path)
                try:
                    _cache.bind_fence(child)
                    assert not child._clear_fence.lock.locked()
                    _cache.clear_fenced(child)
                    assert _cache.clear_generation(child) == 1
                    assert _cache.clear_generation(parent) == 0
                finally:
                    child.close()
        finally:
            parent.close()

    def test_binding_after_close_keeps_the_shared_fence(self, tmp_path):
        reader = _opened(tmp_path)
        writer = _opened(tmp_path)
        generation = _cache.clear_generation(reader)
        reader.close()
        try:
            _cache.bind_fence(reader)
            _cache.clear_fenced(writer)
            assert not _cache.store_unless_cleared(
                reader, generation, "k", 200, {}, b"a"
            )
        finally:
            writer.close()

    def test_same_directory(self, tmp_path):
        _assert_clear_stops_store(
            SQLiteCache(ttl=60, cache_dir=tmp_path),
            SQLiteCache(ttl=60, cache_dir=tmp_path),
        )

    @pytest.mark.skipif(sys.platform == "win32", reason="needs symlinks")
    def test_directory_reached_through_a_symlink(self, tmp_path):
        real = tmp_path / "real"
        real.mkdir()
        link = tmp_path / "link"
        link.symlink_to(real, target_is_directory=True)
        _assert_clear_stops_store(
            SQLiteCache(ttl=60, cache_dir=link),
            SQLiteCache(ttl=60, cache_dir=real),
        )

    def test_relative_directory_built_in_another_working_directory(
        self, tmp_path, monkeypatch
    ):
        (tmp_path / "a").mkdir()
        (tmp_path / "b").mkdir()
        monkeypatch.chdir(tmp_path / "a")
        first = SQLiteCache(ttl=60, cache_dir=Path("cache"))
        monkeypatch.chdir(tmp_path / "b")
        # Both open b/cache/cache.db, where they are first used.
        _assert_clear_stops_store(first, SQLiteCache(ttl=60, cache_dir=Path("cache")))

    def test_clear_whose_connect_fails_still_stops_the_store(
        self, tmp_path, monkeypatch
    ):
        first = SQLiteCache(ttl=60, cache_dir=tmp_path)
        second = SQLiteCache(ttl=60, cache_dir=tmp_path)
        _cache.bind_fence(second)
        generation = _cache.clear_generation(second)

        def refuse(*args, **kwargs):
            raise sqlite3.OperationalError("unable to open database file")

        with monkeypatch.context() as patched:
            patched.setattr(sqlite3, "connect", refuse)
            with pytest.raises(CacheError, match="open the database"):
                _cache.clear_fenced(first)
        assert not _cache.store_unless_cleared(
            second, generation, "GET:http://x/1", 200, {}, b"a"
        )
        first.close()
        second.close()

    def test_failed_attempt_before_identifying_a_file_fences_none(
        self, tmp_path, monkeypatch
    ):
        (tmp_path / "a").mkdir()
        (tmp_path / "b").mkdir()
        # In b, "cache" is a file, so an open there fails before it finds a
        # database.
        (tmp_path / "b" / "cache").write_bytes(b"")
        monkeypatch.chdir(tmp_path / "a")
        reader = SQLiteCache(ttl=60, cache_dir=Path("cache"))
        writer = SQLiteCache(ttl=60, cache_dir=Path("cache"))
        _cache.bind_fence(reader)

        def refuse(*args, **kwargs):
            raise sqlite3.OperationalError("unable to open database file")

        # The writer finds a/cache/cache.db, then fails to connect to it.
        with monkeypatch.context() as patched:
            patched.setattr(sqlite3, "connect", refuse)
            with pytest.raises(CacheError, match="open the database"):
                _cache.clear_fenced(writer)
        generation = _cache.clear_generation(reader)
        monkeypatch.chdir(tmp_path / "b")
        with pytest.raises(CacheError, match="vet the database file"):
            _cache.clear_fenced(writer)
        # That clear identified no file, so a/cache/cache.db stays unfenced.
        assert _cache.store_unless_cleared(
            reader, generation, "GET:http://x/1", 200, {}, b"a"
        )
        reader.close()
        writer.close()

    def test_caches_on_other_files_keep_their_own_fence(self, tmp_path):
        first = SQLiteCache(ttl=60, cache_dir=tmp_path / "a")
        second = SQLiteCache(ttl=60, cache_dir=tmp_path / "b")
        _cache.bind_fence(second)
        generation = _cache.clear_generation(second)
        _cache.clear_fenced(first)
        assert _cache.store_unless_cleared(
            second, generation, "GET:http://x/1", 200, {}, b"a"
        )
        assert second.get("GET:http://x/1") == (200, {}, b"a")
        first.close()
        second.close()
