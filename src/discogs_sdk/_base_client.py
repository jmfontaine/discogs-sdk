from __future__ import annotations

import asyncio
import hashlib
import importlib.metadata
import json
import logging
import math
import os
import random
import time
import urllib.parse
import weakref
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Literal, NoReturn, TypeVar

import httpx2

from discogs_sdk._events import RateLimit, RequestEvent
from discogs_sdk._exceptions import (
    AuthenticationError,
    DiscogsAPIError,
    DiscogsConnectionError,
    DiscogsError,
    ForbiddenError,
    NotFoundError,
    RateLimitError,
    RequestBudgetExhaustedError,
    ValidationError,
)

if TYPE_CHECKING:
    from discogs_sdk._budget import RequestBudget

logger = logging.getLogger("discogs_sdk")

DEFAULT_BASE_URL = "https://api.discogs.com"
DEFAULT_TIMEOUT = 30.0
DEFAULT_CACHE_TTL = 3600.0


# Statuses worth retrying when replaying the request cannot duplicate an effect.
_RETRY_STATUSES: frozenset[int] = frozenset({429, 500, 502, 503, 504})
_SAFE_METHODS: frozenset[str] = frozenset({"GET", "HEAD"})
# Transport failures a fresh attempt can cure. RemoteProtocolError is what a pooled
# keep-alive connection raises once the server has closed it. Every other
# RequestError (e.g. LocalProtocolError, UnsupportedProtocol, ProxyError,
# DecodingError, TooManyRedirects) fails the same way on every attempt.
_TRANSIENT_TRANSPORT_ERRORS: tuple[type[httpx2.RequestError], ...] = (
    httpx2.NetworkError,
    httpx2.TimeoutException,
    httpx2.RemoteProtocolError,
)
# Transport failures that prove no request reached the server.
_PRE_SEND_TRANSPORT_ERRORS: tuple[type[httpx2.RequestError], ...] = (
    httpx2.ConnectError,
    httpx2.ConnectTimeout,
    httpx2.PoolTimeout,
)
# Longest server-requested wait the client sleeps through before retrying. A valid
# Retry-After above it surfaces the response instead: retrying sooner would ignore
# the server, and parking the caller longer is the caller's call. Matches the
# backoff cap.
MAX_RETRY_AFTER = 60.0
# How long pacing holds requests back once a response reports the allowance spent
# without a usable Retry-After: Discogs measures its limit as a moving average over
# 60 seconds and starts afresh after 60 idle ones.
PACING_WINDOW = 60.0
# The clock pacing windows are measured on; unaffected by system clock changes.
_clock = time.monotonic

# An async lazy proxy's shared fetch whose every awaiter was cancelled stops at a
# pacing wait instead of sending once the window ends; nothing else about it
# changes. The proxy counts each fetch's awaiters, a fetch left by its last one
# through cancellation is abandoned (until a new awaiter joins it), and _send()
# marks the task while it waits for a window.
_FETCH_WAITERS: weakref.WeakKeyDictionary[asyncio.Task[Any], int] = (
    weakref.WeakKeyDictionary()
)
_ABANDONED_FETCHES: weakref.WeakSet[asyncio.Task[Any]] = weakref.WeakSet()
_PACING_TASKS: weakref.WeakSet[asyncio.Task[Any]] = weakref.WeakSet()
# Abandoned fetches cancelled at their pacing wait, so not to be joined again.
_STOPPING_FETCHES: weakref.WeakSet[asyncio.Task[Any]] = weakref.WeakSet()


def join_fetch(task: asyncio.Task[Any]) -> None:
    """Count one more awaiter of *task*, which is then no longer abandoned."""
    _FETCH_WAITERS[task] = _FETCH_WAITERS.get(task, 0) + 1
    _ABANDONED_FETCHES.discard(task)


def leave_fetch(task: asyncio.Task[Any], *, cancelled: bool) -> None:
    """Count one awaiter of *task* less; a *cancelled* last one abandons it.

    An abandoned fetch in a pacing wait is cancelled now, and one that reaches a
    pacing wait later stops there (``begin_pacing_wait()``).
    """
    left = _FETCH_WAITERS[task] - 1
    if left:
        _FETCH_WAITERS[task] = left
        return
    del _FETCH_WAITERS[task]
    if cancelled and not task.done():
        _ABANDONED_FETCHES.add(task)
        if task in _PACING_TASKS:
            _STOPPING_FETCHES.add(task)
            task.cancel()


def fetch_stopping(task: asyncio.Task[Any]) -> bool:
    """Whether *task* was abandoned and cancelled at its pacing wait."""
    return task in _STOPPING_FETCHES


def begin_pacing_wait() -> asyncio.Task[Any] | None:
    """Mark the current task as waiting for a pacing window, and return it.

    Raises ``CancelledError`` at once for an abandoned fetch, which then sends
    nothing more.
    """
    task = asyncio.current_task()
    if task is None:  # pragma: no cover - _send() always runs in a task
        return None
    if task in _ABANDONED_FETCHES:
        # Stopping from here on: anything awaiting the proxy meanwhile (an
        # on_request callback reporting this very stop, say) starts afresh.
        _STOPPING_FETCHES.add(task)
        raise asyncio.CancelledError
    _PACING_TASKS.add(task)
    return task


def end_pacing_wait(task: asyncio.Task[Any] | None) -> None:
    """Undo ``begin_pacing_wait()`` for *task*."""
    if task is not None:
        _PACING_TASKS.discard(task)


# Longest message an API error carries in ``args[0]`` and so in ``str(exc)``, which
# logs and tracebacks print whole. ``response_body`` keeps the full payload.
MAX_ERROR_MESSAGE_LENGTH = 500
_DEFAULT_PORTS: dict[str, int] = {"http": 80, "https": 443}


def _url_origin(url: urllib.parse.SplitResult) -> tuple[str, str, int | None]:
    """Scheme, lower-cased host and effective port of *url*.

    Raises ``ValueError`` for a non-numeric or out-of-range port.
    """
    port = url.port
    if port is None:
        port = _DEFAULT_PORTS.get(url.scheme)
    return url.scheme, url.hostname or "", port


def _remove_dot_segments(path: str) -> str:
    """Drop ``.`` and ``..`` path segments (RFC 3986 §5.2.4), as httpx2 does on send."""
    output: list[str] = []
    for segment in path.split("/"):
        if segment == "..":
            if output and output != [""]:
                output.pop()
        elif segment != ".":
            output.append(segment)
    return "/".join(output)


def path_segment(value: str | float) -> str:
    """*value* as one percent-encoded URL path segment.

    Every reserved character is encoded, so ``/``, ``?`` and ``#`` in an identifier
    can never select a different endpoint. The empty string, ``.`` and ``..`` are
    rejected with ``ValueError``: an empty segment leaves the identifier out of the
    path (``/users//wants``, ``/inventory/export/``), and the dot segments survive
    encoding unchanged and are collapsed by HTTP clients before sending.
    """
    segment = urllib.parse.quote(str(value), safe="")
    if segment in {"", ".", ".."}:
        raise ValueError(f"{value!r} is not a valid URL path segment")
    return segment


def omit_falsy(**fields: Any) -> dict[str, Any]:
    """*fields* without the falsy values, in the order given.

    For list filters where ``0``, ``""`` and ``False`` mean "not set": dropping
    ``page=0`` or ``sort=""`` leaves the default in place.
    """
    return {key: value for key, value in fields.items() if value}


def omit_none(**fields: Any) -> dict[str, Any]:
    """*fields* without the ``None`` values, in the order given.

    For requests where ``False``, ``0`` and ``""`` are values to send, such as
    an empty string that clears a field.
    """
    return {key: value for key, value in fields.items() if value is not None}


_Shape = TypeVar("_Shape")

# How a decoded JSON value is named in a malformed-body message.
_JSON_TYPES: dict[type, str] = {
    dict: "an object",
    list: "an array",
    str: "a string",
    int: "a number",
    float: "a number",
    bool: "a boolean",
    type(None): "null",
}


def malformed_body(path: str, name: str, value: object, expected: str) -> DiscogsError:
    """The ``DiscogsError`` for a ``GET`` body whose *name* is not *expected*.

    The message names the endpoint, *name* and the JSON type received, never
    the value itself.
    """
    return DiscogsError(
        f"GET {path}: {name} is {_JSON_TYPES[type(value)]}, expected {expected}"
    )


def expect_json(path: str, name: str, value: object, expected: type[_Shape]) -> _Shape:
    """Return *value* when it is an *expected*, else raise ``malformed_body``."""
    if isinstance(value, expected):
        return value
    raise malformed_body(path, name, value, _JSON_TYPES[expected])


_DEFAULT_ORIGIN = _url_origin(urllib.parse.urlsplit(DEFAULT_BASE_URL))


def may_retry_status(method: str, status_code: int) -> bool:
    """Whether *status_code* allows another attempt for *method*.

    Any status means the server was reached, so a mutation is never replayed:
    the change may already be committed. ``Retry-After`` still reaches callers
    through ``RateLimitError``.
    """
    return method.upper() in _SAFE_METHODS and status_code in _RETRY_STATUSES


def may_retry_transport_error(method: str, exc: httpx2.RequestError) -> bool:
    """Whether *exc* allows another attempt for *method*.

    Reads retry transient failures: network errors, timeouts and a connection the
    server dropped (``RemoteProtocolError``). Deterministic failures (local protocol
    violations, unsupported schemes, proxy errors, undecodable bodies, redirect
    loops) are never retried. Mutations retry only failures that prove no request
    reached the server: the connection was never established or never acquired. A
    read, write or ambiguous timeout, or a dropped connection, may follow a
    committed change.
    """
    if method.upper() in _SAFE_METHODS:
        return isinstance(exc, _TRANSIENT_TRANSPORT_ERRORS)
    return isinstance(exc, _PRE_SEND_TRANSPORT_ERRORS)


def connection_error(exc: httpx2.RequestError) -> DiscogsConnectionError:
    """``DiscogsConnectionError`` for *exc*, the transport failure that ended a request.

    ``transient`` is whether a read failing this way would be retried, whatever the
    method of the request that failed: it classifies the cause, not the request.
    """
    transient = may_retry_transport_error("GET", exc)
    return DiscogsConnectionError(str(exc), transient=transient)


def failed_request_url(exc: httpx2.RequestError, fallback: str) -> str:
    """The fully resolved URL of the request *exc* ended, else *fallback*."""
    try:
        return str(exc.request.url)
    except RuntimeError:  # pragma: no cover - httpx2 attaches it to send errors
        return fallback


def parse_retry_after(value: str | None) -> float | None:
    """Seconds to wait per a ``Retry-After`` header, or None when it is unusable.

    Accepts a finite, non-negative number of seconds or an HTTP-date (RFC 9110),
    the latter measured from now and floored at 0. Anything else yields None.
    """
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        pass
    else:
        return seconds if math.isfinite(seconds) and seconds >= 0 else None
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):  # Overflow: huge year or zone
        return None
    if when.tzinfo is None:  # "-0000" zone: RFC 5322 treats it as UTC
        when = when.replace(tzinfo=UTC)
    return max((when - datetime.now(UTC)).total_seconds(), 0.0)


def error_message(body: dict[str, Any] | str) -> str:
    """Bounded summary of an error body for the exception message.

    A dict body's ``message`` is used only when it is a non-empty string; otherwise
    the whole dict is rendered. Anything longer than ``MAX_ERROR_MESSAGE_LENGTH`` is
    cut to that length, ending in ``…``.
    """
    if isinstance(body, dict):
        message = body.get("message")
        if not isinstance(message, str) or not message:
            message = str(body)
    else:
        message = body
    if len(message) > MAX_ERROR_MESSAGE_LENGTH:
        message = message[: MAX_ERROR_MESSAGE_LENGTH - 1] + "…"
    return message


def raise_for_response(response: httpx2.Response) -> None:
    """Single HTTP-error boundary, applied before any endpoint JSON parsing.

    Any status outside 2xx fails, a redirect or ``304 Not Modified`` included. A
    failing response is decoded as JSON when possible; otherwise its text is
    preserved verbatim, including an empty body, so gateway HTML and blank
    error pages surface as ``DiscogsAPIError`` rather than a JSON decode error.
    """
    if 200 <= response.status_code < 300:
        return

    body: dict[str, Any] | str
    try:
        decoded = response.json()
    except (ValueError, RecursionError):  # Recursion: JSON nested too deep
        body = _body_text(response)
    else:
        body = decoded if isinstance(decoded, dict) else _body_text(response)

    maybe_raise(
        response.status_code,
        body,
        retry_after=response.headers.get("Retry-After"),
        ratelimit=RateLimit.from_headers(response.headers),
        method=response.request.method,
        url=str(response.request.url),
    )


def retried_failure(
    failed: DiscogsError | httpx2.Response | None,
) -> DiscogsError | None:
    """The error a call raises for *failed*, the attempt a refused retry would retry.

    A transport failure is already its ``DiscogsConnectionError``; a response is
    mapped as ``raise_for_response()`` would, only now that a refusal needs it.
    """
    if isinstance(failed, httpx2.Response):
        try:
            raise_for_response(failed)
        except DiscogsAPIError as exc:
            return exc
        return None  # pragma: no cover - only a non-2xx status is retried
    return failed


def _reports_spent(remaining: str | None) -> bool:
    """Whether an ``X-Discogs-Ratelimit-Remaining`` value says nothing is left."""
    try:
        return remaining is not None and int(remaining) <= 0
    except ValueError:
        return False


def _body_text(response: httpx2.Response) -> str:
    """*response*'s text, or its bytes as UTF-8 when its declared charset fails."""
    try:
        return response.text
    # The charset is the server's to name: a body it cannot decode raises
    # UnicodeError (or its subclass, depending on the Python version), and a codec
    # that is not a text encoding, such as base64, can raise anything,
    # AssertionError included.
    except Exception:  # noqa: BLE001
        return response.content.decode("utf-8", errors="replace")


def maybe_raise(
    status_code: int,
    body: dict[str, Any] | str,
    *,
    retry_after: str | None = None,
    ratelimit: RateLimit | None = None,
    method: str | None = None,
    url: str | None = None,
) -> None:
    """Raise the ``DiscogsAPIError`` subclass matching a non-2xx *status_code*.

    *method*, *url* and *ratelimit* identify the failed request on the exception,
    whatever its class; *retry_after* only reaches ``RateLimitError``, raw and as
    parsed by ``parse_retry_after()``. A 1xx or 3xx status raises a plain
    ``DiscogsAPIError`` with a fixed message, since such a body is no error
    message and a redirect page may quote the ``Location`` it points to.
    """
    if 200 <= status_code < 300:
        return

    if status_code < 400:
        try:
            phrase = HTTPStatus(status_code).phrase
        except ValueError:
            phrase = "unknown status"
        message = (
            f"Unexpected status {status_code} ({phrase}): only a 2xx response is "
            "a success"
        )
    else:
        message = error_message(body)

    error_cls: type[DiscogsAPIError]
    match status_code:
        case 401:
            error_cls = AuthenticationError
        case 403:
            error_cls = ForbiddenError
        case 404:
            error_cls = NotFoundError
        case 422:
            error_cls = ValidationError
        case 429:
            raise RateLimitError(
                message,
                status_code=429,
                response_body=body,
                retry_after=retry_after,
                retry_after_seconds=parse_retry_after(retry_after),
                method=method,
                url=url,
                ratelimit=ratelimit,
            )
        case _:
            error_cls = DiscogsAPIError

    raise error_cls(
        message,
        status_code=status_code,
        response_body=body,
        method=method,
        url=url,
        ratelimit=ratelimit,
    )


# Longest Location value quoted in a job-id error, so str(exc) stays bounded.
_MAX_QUOTED_LOCATION = 200


def job_id_from_location(response: httpx2.Response, *, listing: str) -> int:
    """The job id ending the ``Location`` header of an accepted job submission.

    *response* is a 2xx: ``_send()`` raises for every other status first.

    Discogs answers an export request or an inventory upload with the new job's
    URL, absolute or relative, in ``Location``; a trailing slash and a query
    string are ignored. Without a header, or when its last path segment is not an
    ASCII integer, raise ``DiscogsAPIError``: the request was accepted, so the job
    probably exists, and the message points to *listing* instead of a resubmit.
    """
    location = response.headers.get("Location")
    if location:
        try:
            path = urllib.parse.urlsplit(location).path
        except ValueError:  # an unbalanced "[" in the authority
            path = ""
        segment = path.rstrip("/").rpartition("/")[2]
        if segment.isascii() and segment.isdigit():
            return int(segment)
        # Cut after quoting: repr() escapes a character into as many as ten.
        quoted = repr(location)
        if len(quoted) > _MAX_QUOTED_LOCATION:
            quoted = quoted[: _MAX_QUOTED_LOCATION - 1] + "…"
        problem = f"its Location header {quoted} does not end in a job id"
    elif location is None:
        problem = "it has no Location header"
    else:
        problem = "its Location header is empty"
    raise DiscogsAPIError(
        f"Discogs accepted the request, but {problem}. The job probably exists: "
        f"find it with {listing} instead of submitting again.",
        status_code=response.status_code,
        response_body=response.text,
        method=response.request.method,
        url=str(response.request.url),
        ratelimit=RateLimit.from_headers(response.headers),
    )


try:
    _SDK_VERSION = importlib.metadata.version("discogs-sdk")
except (
    importlib.metadata.PackageNotFoundError
):  # pragma: no cover — package is always installed when tests run
    _SDK_VERSION = "0.0.0"

USER_AGENT = f"discogs-sdk/{_SDK_VERSION} +https://github.com/jmfontaine/discogs-sdk"

MediaType = Literal["discogs", "html", "plaintext"]
AuthMode = Literal["none", "token", "oauth", "consumer"]
_AUTH_MODE_LABELS: dict[str, str] = {
    "none": "none (unauthenticated)",
    "token": "personal access token",
    "oauth": "OAuth 1.0a",
    "consumer": "consumer key/secret",
}

_CACHE_KEY_VERSION = "v1"
_KEY_SEPARATOR = "\x1f"


def _digest(*parts: str | None) -> str:
    """Non-reversible fingerprint of credential material, safe to store in a key.

    The preimage is a JSON array, so no credential can forge the boundary between
    two parts: nothing a caller passes can make distinct tuples share a digest.
    """
    preimage = json.dumps([part or "" for part in parts], separators=(",", ":"))
    return hashlib.sha256(preimage.encode()).hexdigest()[:32]


def _raise_incomplete_credentials(mode: str, **credentials: str | None) -> NoReturn:
    missing = sorted(name for name, value in credentials.items() if not value)
    raise ValueError(
        f"{mode} authentication was selected but {', '.join(missing)} "
        f"{'is' if len(missing) == 1 else 'are'} missing. Pass the missing "
        "value(s) to the constructor or set the matching DISCOGS_* "
        "environment variable(s)."
    )


@dataclass(frozen=True, slots=True)
class _Credentials:
    """The selected auth mode and only that mode's credentials; secrets stay out of
    ``repr()``."""

    mode: AuthMode
    token: str | None = field(default=None, repr=False)
    consumer_key: str | None = field(default=None, repr=False)
    consumer_secret: str | None = field(default=None, repr=False)
    oauth: tuple[str, str, str, str] | None = field(default=None, repr=False)


def _select_credentials(
    *,
    token: str | None,
    consumer_key: str | None,
    consumer_secret: str | None,
    access_token: str | None,
    access_token_secret: str | None,
) -> _Credentials:
    """Pick exactly one authentication mode and keep only that mode's credentials.

    Precedence, documented in docs/authentication.md: an explicit personal token
    wins over every environment credential; explicit OAuth access-token
    credentials select OAuth; explicit consumer credentials select consumer auth
    without borrowing environment access tokens; otherwise the environment
    resolves the mode.

    An explicit empty string is rejected before any of that: it is a caller
    mistake (an unset setting), not a request to fall back to the environment.
    An empty environment variable still counts as unset.
    """
    explicit = {
        "access_token": access_token,
        "access_token_secret": access_token_secret,
        "consumer_key": consumer_key,
        "consumer_secret": consumer_secret,
        "token": token,
    }
    empty = [name for name, value in explicit.items() if value == ""]
    if empty:
        raise ValueError(
            f"Empty {'credential' if len(empty) == 1 else 'credentials'} "
            f"passed: {', '.join(empty)}. Pass a non-empty value, or omit "
            "the argument to use the normal credential precedence."
        )

    env = os.environ.get

    if token:
        return _Credentials("token", token=token)

    if access_token or access_token_secret:
        # Explicitly selected OAuth. Missing halves may come from the matching
        # environment variables, but an unrelated env token must not take over.
        key = consumer_key or env("DISCOGS_CONSUMER_KEY")
        secret = consumer_secret or env("DISCOGS_CONSUMER_SECRET")
        oauth_token = access_token or env("DISCOGS_ACCESS_TOKEN")
        oauth_secret = access_token_secret or env("DISCOGS_ACCESS_TOKEN_SECRET")
        if not (key and secret and oauth_token and oauth_secret):
            _raise_incomplete_credentials(
                "OAuth",
                consumer_key=key,
                consumer_secret=secret,
                access_token=oauth_token,
                access_token_secret=oauth_secret,
            )
        return _Credentials(
            "oauth",
            consumer_key=key,
            consumer_secret=secret,
            oauth=(key, secret, oauth_token, oauth_secret),
        )

    if consumer_key or consumer_secret:
        # Explicitly selected consumer auth. Never borrow environment access
        # tokens here; that would silently upgrade to a different identity.
        key = consumer_key or env("DISCOGS_CONSUMER_KEY")
        secret = consumer_secret or env("DISCOGS_CONSUMER_SECRET")
        if not (key and secret):
            _raise_incomplete_credentials(
                "Consumer key/secret", consumer_key=key, consumer_secret=secret
            )
        return _Credentials("consumer", consumer_key=key, consumer_secret=secret)

    # Nothing explicit selected a mode: fall back to the environment.
    env_token = env("DISCOGS_TOKEN")
    if env_token:
        return _Credentials("token", token=env_token)

    key, secret = env("DISCOGS_CONSUMER_KEY"), env("DISCOGS_CONSUMER_SECRET")
    oauth_token, oauth_secret = (
        env("DISCOGS_ACCESS_TOKEN"),
        env("DISCOGS_ACCESS_TOKEN_SECRET"),
    )
    if key and secret and oauth_token and oauth_secret:
        return _Credentials(
            "oauth",
            consumer_key=key,
            consumer_secret=secret,
            oauth=(key, secret, oauth_token, oauth_secret),
        )

    if key and secret:
        return _Credentials("consumer", consumer_key=key, consumer_secret=secret)

    return _Credentials("none")


def resolve_auth_mode(
    *,
    token: str | None = None,
    consumer_key: str | None = None,
    consumer_secret: str | None = None,
    access_token: str | None = None,
    access_token_secret: str | None = None,
) -> AuthMode:
    """Return the auth mode a client built with these credential arguments selects.

    One of ``"token"``, ``"consumer"``, ``"oauth"`` or ``"none"``: what
    ``Discogs(...).auth_mode`` and ``AsyncDiscogs(...).auth_mode`` report for the
    same arguments and ``DISCOGS_*`` environment variables, by the precedence
    documented in docs/authentication.md, since the clients select their mode
    through the same code. Use it to learn which credentials are configured
    without building a client: it reads the environment, builds no HTTP client,
    sends no request and returns no credential value.

    Raises:
        ValueError: An explicit argument is an empty string, or an explicitly
            selected mode is missing a credential that no environment variable
            supplies: the same error a client raises for those arguments.
    """
    return _select_credentials(
        token=token,
        consumer_key=consumer_key,
        consumer_secret=consumer_secret,
        access_token=access_token,
        access_token_secret=access_token_secret,
    ).mode


def _generate_nonce() -> str:
    return os.urandom(16).hex()


def build_oauth_header(
    *,
    consumer_key: str,
    consumer_secret: str,
    token: str = "",
    token_secret: str = "",
    verifier: str = "",
    callback: str = "",
) -> str:
    """Build an OAuth 1.0a Authorization header using PLAINTEXT signatures."""
    # RFC 5849 §3.4.4: each secret is encoded before the two are joined with "&";
    # the joined value is then encoded again like every other header parameter.
    signature = (
        f"{urllib.parse.quote(consumer_secret, safe='')}"
        f"&{urllib.parse.quote(token_secret, safe='')}"
    )
    params = {
        "oauth_consumer_key": consumer_key,
        "oauth_nonce": _generate_nonce(),
        "oauth_signature": signature,
        "oauth_signature_method": "PLAINTEXT",
        "oauth_timestamp": str(int(time.time())),
    }
    if token:
        params["oauth_token"] = token
    if verifier:
        params["oauth_verifier"] = verifier
    if callback:
        params["oauth_callback"] = callback
    header_parts = ", ".join(
        f'{k}="{urllib.parse.quote(v, safe="")}"' for k, v in params.items()
    )
    return f"OAuth {header_parts}"


class BaseClient:
    def __init__(
        self,
        *,
        token: str | None = None,
        consumer_key: str | None = None,
        consumer_secret: str | None = None,
        access_token: str | None = None,
        access_token_secret: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = 3,
        user_agent: str | None = None,
        media_type: MediaType = "discogs",
        on_request: Callable[[RequestEvent], None] | None = None,
        pace_requests: bool = False,
    ) -> None:
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        self.base_url: str = base_url.rstrip("/")
        self.timeout: float = timeout
        self.max_retries: int = max_retries
        self._user_agent: str = user_agent if user_agent else USER_AGENT
        self._media_type: MediaType = media_type
        self._on_request = on_request
        self._ratelimit: RateLimit | None = None
        # Identifies this client's request budgets. Not id(self): a context that
        # outlives the client could then limit a later client reusing that id.
        self._budget_key = object()
        self._pace_requests = pace_requests
        # When the pacing window ends, on _clock(); no window yet.
        self._paced_until = -math.inf

        credentials = _select_credentials(
            token=token,
            consumer_key=consumer_key,
            consumer_secret=consumer_secret,
            access_token=access_token,
            access_token_secret=access_token_secret,
        )
        self._auth_mode: AuthMode = credentials.mode
        self._token: str | None = credentials.token
        self._consumer_key: str | None = credentials.consumer_key
        self._consumer_secret: str | None = credentials.consumer_secret
        self._oauth_credentials: tuple[str, str, str, str] | None = credentials.oauth
        logger.debug("Auth: %s", _AUTH_MODE_LABELS[self._auth_mode])
        self._auth_namespace: str = self._build_auth_namespace()

    @property
    def auth_mode(self) -> AuthMode:
        """Authentication mode selected when the client was constructed.

        One of ``"token"``, ``"consumer"``, ``"oauth"`` or ``"none"``, resolved from
        the constructor arguments and the ``DISCOGS_*`` environment variables with
        the precedence documented in docs/authentication.md;
        ``discogs_sdk.resolve_auth_mode()`` gives the same answer without building
        a client. It tells which kind of credentials the SDK attaches to requests
        without exposing them, and reading it sends no request. Authentication
        configured on an injected ``http_client`` is not reflected.
        """
        return self._auth_mode

    @property
    def ratelimit(self) -> RateLimit | None:
        """Rate limit reported by the most recent live response, or ``None``.

        Every network response carrying all three ``X-Discogs-Ratelimit*``
        headers updates it as it arrives, one that is then retried included;
        cache hits and responses without the headers leave the last known value
        in place. With concurrent requests it holds the value from whichever
        response carrying the headers arrived last, not necessarily the lowest
        ``remaining``: a pacing hint, not a global count.
        """
        return self._ratelimit

    def _record_ratelimit(self, response: httpx2.Response) -> RateLimit | None:
        """Parse *response*'s rate limit and, when it has one, make it the latest.

        Record the pacing window even when the full snapshot is unavailable,
        including on a response rejected by an injected client's hook.
        """
        self._note_allowance(response)
        ratelimit = RateLimit.from_headers(response.headers)
        if ratelimit is not None:
            self._ratelimit = ratelimit
        return ratelimit

    def _note_allowance(self, response: httpx2.Response) -> None:
        """With pacing on, open a window when *response* reports the allowance spent.

        A 429 opens one for its usable ``Retry-After``, capped at
        ``MAX_RETRY_AFTER``, or ``PACING_WINDOW`` without one; any response whose
        ``X-Discogs-Ratelimit-Remaining`` is ``0`` or less opens one of
        ``PACING_WINDOW``, even without the other two rate-limit headers that
        ``client.ratelimit`` needs. The latest such response sets the window, and
        nothing else ends it early, so stale or missing headers never extend it.
        """
        if not self._pace_requests:
            return
        if response.status_code == 429:
            server_wait = parse_retry_after(response.headers.get("Retry-After"))
            window = (
                PACING_WINDOW
                if server_wait is None
                else min(server_wait, MAX_RETRY_AFTER)
            )
        elif _reports_spent(response.headers.get("X-Discogs-Ratelimit-Remaining")):
            window = PACING_WINDOW
        else:
            return
        self._paced_until = _clock() + window

    def _pacing_wait(self) -> float:
        """Seconds left in the pacing window; ``0.0`` outside one or with pacing off."""
        return max(0.0, self._paced_until - _clock())

    def _observe(self, event: RequestEvent) -> None:
        """Hand *event* to the ``on_request`` callback, if any.

        It leaves ``ratelimit`` alone: ``_record_ratelimit()`` recorded each
        response as it arrived, and recording the final one again here could
        overwrite a newer value from a concurrent request.
        """
        if self._on_request is not None:
            self._on_request(event)

    def _refuse(
        self,
        budget: RequestBudget,
        *,
        method: str,
        url: str,
        attempts: int,
        status_code: int | None = None,
        elapsed_ms: float = 0.0,
        ratelimit: RateLimit | None = None,
        cache_age_seconds: float | None = None,
        cache_age_rejected: bool = False,
    ) -> RequestBudgetExhaustedError:
        """Emit the event of a call *budget* stopped and return the error it raises.

        *attempts* counts the attempts the call sent. With none, the event's source
        is ``"refused"``; otherwise it is a ``"network"`` event describing the last
        attempt, with *status_code*, *elapsed_ms* and *ratelimit* from it.
        """
        error = RequestBudgetExhaustedError(
            method.upper(), url, attempts=attempts, limit=budget.limit, budget=budget
        )
        self._observe(
            RequestEvent(
                method=method.upper(),
                url=url,
                status_code=status_code,
                source="network" if attempts else "refused",
                elapsed_ms=elapsed_ms,
                attempts=attempts,
                stored=False,
                ratelimit=ratelimit,
                error=type(error).__name__,
                cache_age_seconds=cache_age_seconds,
                cache_age_rejected=cache_age_rejected,
            )
        )
        return error

    def _build_auth_namespace(self) -> str:
        """Stable, non-reversible identity for cache partitioning.

        Derived only from the selected mode's long-lived credentials, so it stays
        identical across OAuth requests with fresh nonces and across restarts.
        """
        match self._auth_mode:
            case "token":
                return f"token:{_digest(self._token)}"
            case "consumer":
                return f"consumer:{_digest(self._consumer_key, self._consumer_secret)}"
            case "oauth":
                return f"oauth:{_digest(*(self._oauth_credentials or ()))}"
            case _:
                return "anonymous"

    def _build_cache_key(self, method: str, url: str, accept: str) -> str:
        """Version-tagged key partitioned by identity and response representation.

        The unit separator cannot appear in any component, so distinct inputs can
        never produce the same key. Bumping the version retires older entries
        instead of letting them serve as fallback hits.
        """
        return _KEY_SEPARATOR.join(
            (_CACHE_KEY_VERSION, method.upper(), url, accept, self._auth_namespace)
        )

    @property
    def _uses_oauth(self) -> bool:
        return self._auth_mode == "oauth"

    def _build_headers(self) -> dict[str, str]:
        headers = {
            "User-Agent": self._user_agent,
            "Accept": f"application/vnd.discogs.v2.{self._media_type}+json",
        }
        if self._auth_mode == "token":
            headers["Authorization"] = f"Discogs token={self._token}"
        elif self._auth_mode == "consumer":
            headers["Authorization"] = (
                f"Discogs key={self._consumer_key}, secret={self._consumer_secret}"
            )
        # OAuth headers are per-request (need fresh nonce/timestamp),
        # so they are added in _build_oauth_header_for_request() instead.
        return headers

    def _build_oauth_header_for_request(self) -> str:
        credentials = self._oauth_credentials
        if credentials is None:
            raise ValueError("OAuth is not the selected authentication mode")
        consumer_key, consumer_secret, token, token_secret = credentials
        return build_oauth_header(
            consumer_key=consumer_key,
            consumer_secret=consumer_secret,
            token=token,
            token_secret=token_secret,
        )

    def _build_url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    def _resolve_next_url(self, next_url: str) -> str:
        """Turn a pagination ``next`` link from a response body into the URL to request.

        Discogs emits absolute links on its own origin even when ``base_url`` points
        at a proxy, so a link is trusted on that origin or the configured one, and is
        always rebased onto ``base_url``. Any other origin raises before a request,
        and the credentials it would carry, leaves the process.
        """
        base = urllib.parse.urlsplit(self.base_url)
        base_origin = _url_origin(base)
        try:
            link = urllib.parse.urlsplit(next_url)
            origin = _url_origin(link)
        except ValueError:  # Unbalanced IPv6 brackets, unparsable port
            raise DiscogsError("Refusing to follow malformed pagination link") from None
        if origin not in (base_origin, _DEFAULT_ORIGIN):
            if not link.netloc:
                raise DiscogsError(
                    "Refusing to follow pagination link without an origin"
                )
            # Drop any userinfo: the message names where the link points, nothing more.
            host = link.netloc.rpartition("@")[2]
            raise DiscogsError(
                f"Refusing to follow pagination link to untrusted origin "
                f"{link.scheme}://{host}"
            )
        # Resolved first, as httpx2 would after concatenation, so `..` cannot climb
        # out of the base path.
        path = _remove_dot_segments(link.path)
        # A rewriting proxy hands back links that already carry the base path.
        if origin == base_origin and (
            path == base.path or path.startswith(f"{base.path}/")
        ):
            path = path[len(base.path) :]
        query = f"?{link.query}" if link.query else ""
        return f"{self.base_url}{path}{query}"

    def _retry_delay(self, attempt: int, retry_after: str | None = None) -> float:
        server_wait = parse_retry_after(retry_after)
        if server_wait is not None:
            return server_wait
        # Exponential backoff (2^attempt) capped at 60s, plus random jitter to
        # avoid thundering herd
        return min(2**attempt, 60) + random.random()
