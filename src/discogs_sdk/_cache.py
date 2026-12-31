"""TTL-based response cache with pluggable backends."""

from __future__ import annotations

import errno
import json
import logging
import os
import sqlite3
import stat
import threading
import time
import weakref
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Self

from discogs_sdk._exceptions import CacheError

logger = logging.getLogger("discogs_sdk")

# Type alias for cached response tuples: (status_code, headers, body)
CacheEntry = tuple[int, dict[str, str], bytes]

# A read drops its own expired entry, but nobody may ask for a key again, so the
# built-in backends also sweep every expired entry once per this many stores.
_SWEEP_INTERVAL = 100
_SWEEP_SQL = "DELETE FROM cache_entries WHERE expires_at <= ?"

# Files SQLite keeps next to the database: the rollback journal and the WAL pair.
_SIDECAR_SUFFIXES = ("-journal", "-wal", "-shm")
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
# Closing any descriptor of a file drops every POSIX lock this process holds on
# it, SQLite's included. A database an open SQLiteCache in this process uses was
# vetted when that cache opened it, so it is not reopened for vetting. Sqlite3
# connections opened outside SQLiteCache are invisible here. _OPEN_LOCK covers
# the lookup, the vetting and the connect; nothing on a GC path takes it.
_OPEN_CACHES: weakref.WeakSet[SQLiteCache] = weakref.WeakSet()
_OPEN_LOCK = threading.Lock()


def _make_private_dirs(path: Path) -> None:
    """Create *path* and its missing parents as ``0o700``; leave existing ones be."""
    missing: list[Path] = []
    # An anchor is its own parent; one that does not exist fails in mkdir below.
    while not path.exists() and path.parent != path:
        missing.append(path)
        path = path.parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o700, exist_ok=True)


def _open_nofollow(path: Path, *, create: bool) -> int:
    """Open *path* without following a symlink, creating it ``0o600`` if asked.

    A file this process may only read is opened read-only instead, so it still
    reaches SQLite, whose read-only errors the cache degrades on.
    """
    flags = os.O_RDWR | _NOFOLLOW | (os.O_CREAT if create else 0)
    try:
        return os.open(path, flags, 0o600)
    except OSError as exc:
        # O_NOFOLLOW reports a symlink as ELOOP (EMLINK on FreeBSD).
        if exc.errno in (errno.ELOOP, errno.EMLINK, errno.EISDIR):
            raise _not_private(path) from exc
        if exc.errno not in (errno.EACCES, errno.EPERM, errno.EROFS):
            raise
        # O_NONBLOCK keeps a FIFO from blocking until a writer appears.
        nonblock = getattr(os, "O_NONBLOCK", 0)
        return os.open(path, os.O_RDONLY | nonblock | _NOFOLLOW)


def _not_private(path: Path) -> PermissionError:
    return PermissionError(f"{path} is not a regular file owned by the current user")


def _vet(fd: int, path: Path) -> None:
    """Refuse anything but a regular file the current user owns; make it 0o600."""
    if os.name != "posix":  # pragma: no cover - Windows has no POSIX modes
        return
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
        raise _not_private(path)
    if info.st_mode & 0o077:
        os.fchmod(fd, 0o600)


def _secure_database(path: Path) -> None:
    """Create or vet *path* and vet its sidecars, unless this process has it open.

    Call with ``_OPEN_LOCK`` held.
    """
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        pass
    else:
        file_id = (info.st_dev, info.st_ino)
        if any(c._db is not None and c._file_id == file_id for c in _OPEN_CACHES):
            return
    for candidate, create in [
        (path, True),
        *((path.with_name(path.name + s), False) for s in _SIDECAR_SUFFIXES),
    ]:
        try:
            fd = _open_nofollow(candidate, create=create)
        except FileNotFoundError:
            continue
        try:
            _vet(fd, candidate)
        finally:
            os.close(fd)


class _ClearFence:
    """Orders the SDK's clears of one cache against the stores of reads in flight.

    A read notes ``generation`` before it sends and stores its response only if
    the number is unchanged; a clear moves it on. Both happen under ``lock``, so
    a read sent before a clear and answered after it never stores pre-clear data.
    """

    __slots__ = ("__weakref__", "generation", "lock")

    def __init__(self) -> None:
        self.generation = 0
        self.lock = threading.Lock()

    def __reduce__(self) -> tuple[type[_ClearFence], tuple[()]]:
        # A lock cannot be pickled, and a copy of a cache is a separate cache with
        # no read in flight, so a pickled or deep-copied fence starts afresh.
        return (_ClearFence, ())


# SQLiteCache instances in this process that open the same database file, by
# any path, share one clear fence, keyed by the file's (st_dev, st_ino), so a
# clear through one keeps reads noted through another from storing. A fence
# lives as long as a cache holds it.
_SHARED_FENCES: weakref.WeakValueDictionary[tuple[int, int], _ClearFence] = (
    weakref.WeakValueDictionary()
)
_SHARED_FENCES_LOCK = threading.Lock()


def _shared_fence(file_id: tuple[int, int]) -> _ClearFence:
    """Return the clear fence of the database file *file_id*, made on first use."""
    with _SHARED_FENCES_LOCK:
        fence = _SHARED_FENCES.get(file_id)
        if fence is None:
            fence = _ClearFence()
            _SHARED_FENCES[file_id] = fence
        return fence


def _forget_shared_fences() -> None:
    # A forked child is another process, which the parent's clears never reach,
    # and a fence lock some parent thread held at the fork stays held in it.
    global _SHARED_FENCES, _SHARED_FENCES_LOCK
    _SHARED_FENCES = weakref.WeakValueDictionary()
    _SHARED_FENCES_LOCK = threading.Lock()


if hasattr(os, "register_at_fork"):  # pragma: no branch - platform dependent
    os.register_at_fork(after_in_child=_forget_shared_fences)


class ResponseCache(ABC):
    """Abstract base for response caches.

    Subclasses implement storage; the base class owns the TTL contract.

    The built-in backends drop an expired entry when its key is read, and also
    remove every expired entry at least once per 100 stores (``SQLiteCache``
    also does when it opens). Entries still within the TTL are kept, so their
    number is bounded by the TTL times the store rate, not by a fixed count.
    Subclasses choose their own policy: no method here requires a sweep.

    ``AsyncDiscogs`` may call ``get_with_age``, ``get``, ``set``, ``delete``
    and ``clear`` from worker threads so that disk I/O never blocks the
    event loop, while ``clear_cache()`` and ``close()`` run on the calling
    thread, and concurrent requests overlap. A backend must therefore be
    thread-safe even when only one async client uses it; the built-in ones take
    a lock.

    Every client sharing an instance keeps a read that was sent before one of
    the clients cleared it (``clear_cache()``, or the clear after a successful
    write) from storing its response, so a backend needs nothing for that. A
    ``clear()`` called on the backend directly is not one of those clears.
    ``SQLiteCache`` instances in one process that open the same database file
    count as one cache for this.
    """

    _clear_fence: _ClearFence

    def __new__(cls, *args: Any, **kwargs: Any) -> Self:
        cache = super().__new__(cls)
        # Set here, not in __init__, so a subclass that never calls
        # super().__init__() gets one too.
        cache._clear_fence = _ClearFence()
        return cache

    def __init__(self, ttl: float) -> None:
        self._ttl = ttl

    @abstractmethod
    def get(self, key: str) -> CacheEntry | None:
        """Return ``(status_code, headers, body)`` if fresh, ``None`` on miss/expired."""

    def get_with_age(self, key: str) -> tuple[CacheEntry | None, float | None]:
        """Return the entry and its age in seconds at lookup, or ``(None, None)``.

        Override to report age from the same snapshot as the entry. The default
        calls ``get`` and reports unknown age, usable only without an age limit.
        """
        return self.get(key), None

    @abstractmethod
    def set(
        self, key: str, status_code: int, headers: dict[str, str], body: bytes
    ) -> None:
        """Store a response, or raise if it could not be stored.

        Raising is how a backend reports a failed store. The response is good
        either way, so the client logs the failure as a warning, still returns
        the response, and reports ``stored=False`` in the call's
        ``RequestEvent``. ``SQLiteCache`` raises ``CacheError`` when its store
        fails.
        """

    def delete(self, key: str) -> None:
        """Drop the entry for *key*, if any. Does nothing unless overridden.

        The client calls it for a cached entry it rejected because the body no
        longer parses for the SDK's models or its status is not 2xx, which the
        SDK never stores. Deletion is best effort: an exception
        is logged and ignored, and the SDK does not rely on it for correctness,
        since it parses every hit and never serves one that fails. A backend
        that keeps this default holds such an entry until a later fetch stores
        a valid body over it or it expires.
        """

    @abstractmethod
    def clear(self) -> None:
        """Drop all entries, or raise if they could not all be dropped.

        Raising is how a backend reports a failed purge: ``clear_cache()``
        re-raises a ``CacheError`` as it is and wraps any other exception in
        one, while the clear that follows a successful write logs the failure
        and returns, since the write has already happened. ``SQLiteCache``
        raises ``CacheError`` when its purge fails.
        """

    @abstractmethod
    def close(self) -> None:
        """Release resources. No-op if not applicable."""

    def _fence_bound(self) -> bool:
        """Whether ``_clear_fence`` is settled. It is from the start here."""
        return True

    def _bind_fence(self) -> None:
        """Settle ``_clear_fence``; may do I/O. Nothing to do here."""


def fence_bound(cache: ResponseCache) -> bool:
    """Whether *cache* can note a generation without ``bind_fence()`` first."""
    return cache._fence_bound()


def bind_fence(cache: ResponseCache) -> None:
    """Settle *cache*'s fence; ``SQLiteCache`` opens its database for it.

    Blocking: an async caller runs it on a worker thread. An exception the open
    raises propagates.
    """
    cache._bind_fence()


def clear_generation(cache: ResponseCache) -> int:
    """Return the number a read notes before it sends, for ``store_unless_cleared``.

    Call ``bind_fence()`` first unless ``fence_bound()`` holds.
    """
    return cache._clear_fence.generation


def store_unless_cleared(
    cache: ResponseCache,
    generation: int,
    key: str,
    status_code: int,
    headers: dict[str, str],
    body: bytes,
) -> bool:
    """Store a response unless *cache* was cleared since *generation* was noted.

    Return whether ``set()`` was called; an exception it raises propagates.
    """
    fence = cache._clear_fence
    with fence.lock:
        if fence.generation != generation:
            return False
        cache.set(key, status_code, headers, body)
    return True


def clear_fenced(cache: ResponseCache) -> None:
    """Clear *cache*, and keep every read sent before this call from storing.

    The generation moves before ``clear()`` runs, so a clear that raises still
    keeps those reads out: what it failed to drop may be stale already, and no
    more pre-clear data should join it. An exception ``clear()`` raises
    propagates, and so does one raised while ``SQLiteCache`` opens its database
    to take the fence of its file. The generation moves then too: once the file
    is identified, before the connect, that fence is the file's.
    """
    try:
        cache._bind_fence()
    except Exception:
        fence = cache._clear_fence
        with fence.lock:
            fence.generation += 1
        raise
    fence = cache._clear_fence
    with fence.lock:
        fence.generation += 1
        cache.clear()


# Every column the SDK reads back comes as the storage type set() writes, or as
# NULL when it is another. Only stored_at may be NULL. The headers come
# as bytes in the database's text encoding, decoded here: a TEXT value that is
# not valid in it would make fetching the row itself fail, and the row could
# then never be dropped.
_SELECT_ENTRY = (
    "SELECT"
    " CASE WHEN typeof(expires_at) IN ('integer', 'real') THEN expires_at END,"
    " CASE WHEN typeof(status) = 'integer' THEN status END,"
    " CASE WHEN typeof(headers) = 'text' THEN CAST(headers AS BLOB) END,"
    " CASE WHEN typeof(body) = 'blob' THEN body END,"
    " {} FROM cache_entries WHERE key = ?"
)
_GET_SQL = _SELECT_ENTRY.format(
    "CASE WHEN typeof(stored_at) IN ('integer', 'real') THEN stored_at END"
)
_LEGACY_GET_SQL = _SELECT_ENTRY.format("NULL")


def _decode_row(
    expires_at: float | None,
    status: int | None,
    headers_json: bytes | None,
    body: bytes | None,
    _stored_at: float | None,
) -> CacheEntry | str:
    """Return the entry a ``_GET_SQL`` row holds, or why it holds none."""
    if expires_at is None:
        return "expiry is not a number"
    if status is None:
        return "status is not an integer"
    if body is None:
        return "body is not a blob"
    if headers_json is None:
        return "headers are not text"
    try:
        # Bytes, so json detects UTF-16 from a database created with it.
        headers = json.loads(headers_json)
    except (ValueError, RecursionError):
        return "headers are not JSON"
    # ASCII, since the client rebuilds a response from these strings and encodes
    # header strings as ASCII, and that also keeps out the lone surrogates json
    # lets through from bytes.
    if not isinstance(headers, dict) or not all(
        isinstance(name, str)
        and isinstance(value, str)
        and name.isascii()
        and value.isascii()
        for name, value in headers.items()
    ):
        return "headers are not a mapping of ASCII strings"
    return status, headers, body


class _TimedCache(ResponseCache):
    """Keep the three-item get() contract, including existing overrides."""

    @abstractmethod
    def _lookup(self, key: str) -> tuple[CacheEntry | None, float | None]: ...

    def get(self, key: str) -> CacheEntry | None:
        return self._lookup(key)[0]

    def get_with_age(self, key: str) -> tuple[CacheEntry | None, float | None]:
        if type(self).get is not _TimedCache.get:
            # A subclass may filter or replace the entry. Never bypass its get
            # or attach an age from a second, possibly different read.
            return super().get_with_age(key)
        return self._lookup(key)


class MemoryCache(_TimedCache):
    """In-memory cache using ``time.monotonic()`` (immune to clock adjustments)."""

    def __init__(self, ttl: float) -> None:
        super().__init__(ttl)
        self._lock = threading.Lock()
        self._store: dict[str, tuple[float, float, CacheEntry]] = {}
        self._stores = 0

    def _lookup(self, key: str) -> tuple[CacheEntry | None, float | None]:
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None, None
            expires_at, stored_at, response = entry
            now = time.monotonic()
            if now >= expires_at:
                del self._store[key]
                return None, None
            return response, now - stored_at

    def set(
        self, key: str, status_code: int, headers: dict[str, str], body: bytes
    ) -> None:
        with self._lock:
            now = time.monotonic()
            self._store[key] = (now + self._ttl, now, (status_code, headers, body))
            self._stores += 1
            if self._stores >= _SWEEP_INTERVAL:
                self._stores = 0
                expired = [k for k, e in self._store.items() if e[0] <= now]
                for expired_key in expired:
                    del self._store[expired_key]

    def delete(self, key: str) -> None:
        with self._lock:
            self._store.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()

    def close(self) -> None:
        pass


class SQLiteCache(_TimedCache):
    """SQLite-backed cache using ``time.time()`` (survives process restarts).

    Constructing one does no I/O. The directory is created and the database
    vetted and opened by the first ``get``, ``set`` or ``clear``, or by
    ``open()`` for a caller that wants any failure up front. Several threads
    reaching that point together open it once. A failure to create the
    directory, vet the database or connect to it raises ``CacheError`` naming
    the path and the operation, chained to the cause, and the next use tries
    again.

    The database holds private response bodies, so it is kept to the current
    user: a directory created here is ``0o700`` and ``cache.db`` is ``0o600``
    (SQLite gives its journal and WAL files the same mode). On POSIX, an existing
    ``cache.db`` or sidecar that is a symlink, not a regular file, or owned by
    someone else fails the open with ``CacheError`` chained to a
    ``PermissionError``; group or other permissions on an owned one are removed.

    The database runs in WAL mode with ``synchronous=NORMAL``, so it may create
    ``cache.db-wal`` and ``cache.db-shm`` next to ``cache.db``. Once open, a
    database error (locked, read-only, full or corrupt) in ``get`` or ``delete``
    is logged as a warning and never raised: ``get`` reports a miss and
    ``delete`` leaves the entry. ``set`` and ``clear`` raise ``CacheError``
    instead, chained to the SQLite error, and leave the entries as they were;
    a client logs a failed store and still returns the response, so a broken
    database never fails a request. A row that holds no usable entry (a status
    or expiry that is not a number, headers that are not a JSON mapping of
    ASCII strings, a body that is not a blob) is logged as a warning, deleted
    unless the database refuses, and reported as a miss by ``get``. Using the
    cache after ``close()`` raises ``RuntimeError``.

    Instances in one process that open the same database file, by any path,
    share their clear fence: a client's ``clear_cache()``, or its clear after a
    successful write, keeps reads in flight through any of them from storing.
    Other processes using the file are not coordinated.
    """

    def __init__(self, ttl: float, cache_dir: Path) -> None:
        super().__init__(ttl)
        self._lock = threading.Lock()
        self._dir = cache_dir
        self._path = cache_dir / "cache.db"
        self._db: sqlite3.Connection | None = None
        self._file_id: tuple[int, int] | None = None
        self._closed = False
        self._table_ready = False
        self._has_stored_at = False
        self._index_ready = False
        self._stores = 0

    def open(self) -> None:
        """Open the database now instead of at first use; a no-op once open.

        Raises:
            CacheError: The directory could not be created, or the database
                could not be vetted or opened.
            RuntimeError: The cache is closed.
        """
        with self._lock:
            self._connection()

    def _error(self, action: str, exc: Exception) -> CacheError:
        return CacheError(
            f"SQLite cache {self._path}: could not {action}: {exc}",
            operation=action,
            path=self._path,
        )

    def _connection(self) -> sqlite3.Connection:
        """Return the connection, opening it on first use. Needs ``self._lock``."""
        # A real check, not an assert: ``python -O`` must not change the outcome.
        if self._closed:
            raise RuntimeError("SQLiteCache is closed")
        if self._db is not None:
            return self._db
        # Each attempt starts on a fence of its own, so a clear whose attempt
        # fails before it identifies the file fences no file an earlier failed
        # attempt identified.
        self._clear_fence = _ClearFence()
        try:
            _make_private_dirs(self._dir)
        except OSError as exc:
            raise self._error("create the cache directory", exc) from exc
        with _OPEN_LOCK:
            try:
                _secure_database(self._path)
                # The vetted file, which _secure_database created if missing.
                info = os.stat(self._path)
            except OSError as exc:
                raise self._error("vet the database file", exc) from exc
            # Taken before the connect, so a clear whose connect fails still
            # fences the reads of other caches on this file. No read noted the
            # fence this replaces: a read binds the fence before noting it.
            self._clear_fence = _shared_fence((info.st_dev, info.st_ino))
            try:
                db = sqlite3.connect(self._path, check_same_thread=False)
            except sqlite3.Error as exc:
                raise self._error("open the database", exc) from exc
            self._file_id = (info.st_dev, info.st_ino)
            self._db = db
            _OPEN_CACHES.add(self)
        # WAL lets readers run beside a writer, and NORMAL drops the fsync on every
        # commit. Both are optimisations: on failure the SQLite defaults stay.
        try:
            mode = db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        except sqlite3.Error as exc:
            self._warn("set PRAGMA journal_mode=WAL", exc)
        else:
            # SQLite reports a mode it cannot switch to by returning the old one.
            if str(mode).lower() != "wal":
                self._warn("set PRAGMA journal_mode=WAL", f"mode stays {mode}")
        try:
            db.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.Error as exc:
            self._warn("set PRAGMA synchronous=NORMAL", exc)
        try:
            self._ensure_table(db)
        except sqlite3.Error as exc:
            self._fail(db, "create the cache table", exc)
        return db

    def _fence_bound(self) -> bool:
        # Open, the cache has the fence of its database file for good; closed,
        # it keeps the one it had.
        return self._db is not None or self._closed

    def _bind_fence(self) -> None:
        with self._lock:
            if not self._closed:
                self._connection()

    def _ensure_table(self, db: sqlite3.Connection) -> None:
        # Every operation retries until it lands, so a lock another process held
        # while this one started does not disable the cache for good.
        if self._table_ready:
            return
        db.execute(
            "CREATE TABLE IF NOT EXISTS cache_entries ("
            "  key TEXT PRIMARY KEY,"
            "  expires_at REAL NOT NULL,"
            "  status INTEGER NOT NULL,"
            "  headers TEXT NOT NULL,"
            "  body BLOB NOT NULL,"
            "  stored_at REAL"
            ")"
        )
        db.commit()
        self._table_ready = True
        # Once per instance, as soon as the table is there: rows left expired by
        # earlier runs would otherwise stay until read again.
        self._sweep(db)

    def _sweep(self, db: sqlite3.Connection) -> None:
        """Delete every expired row. Needs the table and ``self._lock``."""
        try:
            # The index lets the sweep skip the fresh rows. It is made here, not
            # with the table, so a database this process cannot write, made
            # before the index existed, still serves its rows, and a lock that
            # stopped it is retried by the next sweep.
            if not self._index_ready:
                db.execute(
                    "CREATE INDEX IF NOT EXISTS cache_entries_expires_at "
                    "ON cache_entries (expires_at)"
                )
                db.commit()
                self._index_ready = True
            db.execute(_SWEEP_SQL, (time.time(),))
            db.commit()
        except sqlite3.Error as exc:
            self._fail(db, "purge expired entries", exc)

    def _warn(self, action: str, error: object) -> None:
        logger.warning("SQLite cache %s: could not %s: %s", self._path, action, error)

    def _fail(self, db: sqlite3.Connection, action: str, exc: sqlite3.Error) -> None:
        """Log a failed operation and end its transaction so no lock stays held."""
        self._warn(action, exc)
        self._rollback(db)

    @staticmethod
    def _rollback(db: sqlite3.Connection) -> None:
        try:
            db.rollback()
        except sqlite3.Error:
            pass  # Preserve the original failure.

    def _check_storage_time(self, db: sqlite3.Connection) -> bool:
        # A read-only legacy file stays usable. Until the column exists another
        # connection may add it, so remember only a positive result.
        if not self._has_stored_at:
            self._has_stored_at = any(
                row[1] == "stored_at"
                for row in db.execute("PRAGMA table_info(cache_entries)")
            )
        return self._has_stored_at

    def _lookup(self, key: str) -> tuple[CacheEntry | None, float | None]:
        with self._lock:
            db = self._connection()
            try:
                self._ensure_table(db)
                sql = _GET_SQL if self._check_storage_time(db) else _LEGACY_GET_SQL
                row = db.execute(sql, (key,)).fetchone()
                if row is None:
                    return None, None
                entry = _decode_row(*row)
                if isinstance(entry, str):
                    # Unusable: edited, corrupt, or holding a header no response
                    # can carry. Read again in a write transaction, so a row
                    # another cache on this file has just replaced is kept, then
                    # dropped here, since the lock is held and delete() would
                    # take it again.
                    db.execute("BEGIN IMMEDIATE")
                    row = db.execute(sql, (key,)).fetchone()
                    entry = None if row is None else _decode_row(*row)
                    if isinstance(entry, str):
                        logger.warning(
                            "SQLite cache %s: dropping a malformed entry: %s",
                            self._path,
                            entry,
                        )
                        db.execute("DELETE FROM cache_entries WHERE key = ?", (key,))
                        entry = None
                    db.commit()
                    if entry is None:
                        return None, None
                now = time.time()
                if now >= row[0]:
                    db.execute("DELETE FROM cache_entries WHERE key = ?", (key,))
                    db.commit()
                    return None, None
            except sqlite3.Error as exc:
                self._fail(db, "read an entry", exc)
                return None, None
            stored_at = row[4]
            # A clock that moved backwards cannot establish freshness.
            age = (
                now - stored_at if stored_at is not None and stored_at <= now else None
            )
            return entry, age

    def set(
        self, key: str, status_code: int, headers: dict[str, str], body: bytes
    ) -> None:
        with self._lock:
            db = self._connection()
            try:
                self._ensure_table(db)
                if not self._check_storage_time(db):
                    # Upgrade on the first write. Recheck under the writer lock
                    # in case another connection got there first.
                    db.execute("BEGIN IMMEDIATE")
                    if not self._check_storage_time(db):
                        db.execute(
                            "ALTER TABLE cache_entries ADD COLUMN stored_at REAL"
                        )
                now = time.time()
                db.execute(
                    "INSERT OR REPLACE INTO cache_entries "
                    "(key, expires_at, status, headers, body, stored_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (key, now + self._ttl, status_code, json.dumps(headers), body, now),
                )
                db.commit()
                self._has_stored_at = True
            except sqlite3.Error as exc:
                # The caller decides what a failed store means, so it is raised,
                # not logged; the rollback ends the transaction so no lock stays.
                self._rollback(db)
                raise self._error("store an entry", exc) from exc
            self._stores += 1
            if self._stores >= _SWEEP_INTERVAL:
                self._stores = 0
                self._sweep(db)

    def delete(self, key: str) -> None:
        with self._lock:
            db = self._connection()
            try:
                self._ensure_table(db)
                db.execute("DELETE FROM cache_entries WHERE key = ?", (key,))
                db.commit()
            except sqlite3.Error as exc:
                self._fail(db, "delete an entry", exc)

    def clear(self) -> None:
        with self._lock:
            db = self._connection()
            try:
                self._ensure_table(db)
                db.execute("DELETE FROM cache_entries")
                db.commit()
            except sqlite3.Error as exc:
                # The caller asked for the purge, so its failure is raised, not
                # logged; the rollback leaves every entry in place.
                self._rollback(db)
                raise self._error("clear the cache", exc) from exc

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._db is not None:
                # Unregistered first: once the connection closes, its inode number
                # may be reused by a new file that has to be vetted.
                db, self._db = self._db, None
                db.close()
