"""`resolve_auth_mode()` answers what a client selects, without building one.

Both clients select their mode in `BaseClient`, so comparing with `Discogs` covers
`AsyncDiscogs` too.
"""

from __future__ import annotations

import httpx2
import pytest

from discogs_sdk import AuthMode, Discogs, resolve_auth_mode

_TOKEN_ENV = {"DISCOGS_TOKEN": "env-token"}
_CONSUMER_ENV = {
    "DISCOGS_CONSUMER_KEY": "env-ck",
    "DISCOGS_CONSUMER_SECRET": "env-cs",
}
_ACCESS_ENV = {
    "DISCOGS_ACCESS_TOKEN": "env-at",
    "DISCOGS_ACCESS_TOKEN_SECRET": "env-ats",
}
_OAUTH_ENV = {**_CONSUMER_ENV, **_ACCESS_ENV}
_EXPLICIT_CONSUMER = {"consumer_key": "ck", "consumer_secret": "cs"}
_EXPLICIT_OAUTH = {
    **_EXPLICIT_CONSUMER,
    "access_token": "at",
    "access_token_secret": "ats",
}


@pytest.mark.parametrize(
    ("env", "kwargs", "expected"),
    [
        ({}, {}, "none"),
        (_TOKEN_ENV, {}, "token"),
        (_CONSUMER_ENV, {}, "consumer"),
        (_OAUTH_ENV, {}, "oauth"),
        ({**_TOKEN_ENV, **_OAUTH_ENV}, {}, "token"),
        (_ACCESS_ENV, {}, "none"),
        ({"DISCOGS_CONSUMER_KEY": "env-ck", **_ACCESS_ENV}, {}, "none"),
        ({"DISCOGS_TOKEN": "", **_CONSUMER_ENV}, {}, "consumer"),
        ({**_CONSUMER_ENV, "DISCOGS_ACCESS_TOKEN": ""}, {}, "consumer"),
        (_OAUTH_ENV, {"token": "t"}, "token"),
        (_TOKEN_ENV, _EXPLICIT_OAUTH, "oauth"),
        ({**_TOKEN_ENV, **_OAUTH_ENV}, _EXPLICIT_CONSUMER, "consumer"),
        (_OAUTH_ENV, {"access_token": "at"}, "oauth"),
        ({**_TOKEN_ENV, **_OAUTH_ENV}, {"access_token_secret": "ats"}, "oauth"),
        ({**_TOKEN_ENV, **_CONSUMER_ENV}, {"consumer_key": "ck"}, "consumer"),
        ({**_TOKEN_ENV, **_OAUTH_ENV}, {"consumer_secret": "cs"}, "consumer"),
    ],
    ids=[
        "nothing",
        "env-token",
        "env-consumer",
        "env-oauth",
        "env-token-beats-env-oauth",
        "env-access-token-only",
        "env-oauth-without-consumer-secret",
        "empty-env-token-is-unset",
        "empty-env-access-token-is-unset",
        "explicit-token-beats-env-oauth",
        "explicit-oauth-beats-env-token",
        "explicit-consumer-beats-env-token-and-oauth",
        "explicit-access-token-completed-by-env",
        "explicit-access-secret-beats-env-token",
        "explicit-consumer-key-completed-by-env",
        "explicit-consumer-secret-beats-env-oauth",
    ],
)
def test_matches_the_client(monkeypatch, env, kwargs, expected: AuthMode):
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    assert resolve_auth_mode(**kwargs) == expected
    with Discogs(**kwargs) as client:
        assert client.auth_mode == expected


@pytest.mark.parametrize(
    "kwargs",
    [
        {"token": ""},
        {"token": "t", "access_token": ""},
        {"access_token": "at", "access_token_secret": "ats"},
        {"consumer_key": "ck"},
    ],
    ids=[
        "empty-token",
        "empty-beside-a-token",
        "incomplete-oauth",
        "incomplete-consumer",
    ],
)
def test_rejects_what_the_client_rejects(kwargs):
    with pytest.raises(ValueError) as resolved:
        resolve_auth_mode(**kwargs)
    with pytest.raises(ValueError) as constructed:
        Discogs(**kwargs)

    assert str(resolved.value) == str(constructed.value)


def test_builds_no_http_client(monkeypatch):
    for name, value in {**_TOKEN_ENV, **_OAUTH_ENV}.items():
        monkeypatch.setenv(name, value)

    def refuse(*args, **kwargs):
        raise AssertionError("an HTTP client was built")

    monkeypatch.setattr(httpx2.Client, "__init__", refuse)
    monkeypatch.setattr(httpx2.AsyncClient, "__init__", refuse)

    assert resolve_auth_mode() == "token"
    assert resolve_auth_mode(**_EXPLICIT_CONSUMER) == "consumer"
    with pytest.raises(AssertionError, match="an HTTP client was built"):
        Discogs()
