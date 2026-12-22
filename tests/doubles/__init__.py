"""Simulated Discogs services and cache doubles shared by ``tests/async`` and ``tests/sync``.

Twin test files that import a double from here face the same inputs.
Only client-independent parts belong here: client construction, calls, awaits,
concurrency controls and assertions stay in each tree. Every module exports
definitions, never state: a server records its requests and counts its failures on
the instance a test builds, a cache double is built per test, and an exception is
built from its definition by the test that raises it.
"""
