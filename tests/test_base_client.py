"""Tests for BaseClient pure logic (no HTTP)."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from urllib.parse import unquote

import httpx2
import pytest

from discogs_sdk._base_client import (
    MAX_ERROR_MESSAGE_LENGTH,
    USER_AGENT,
    BaseClient,
    build_oauth_header,
    failed_request_url,
    maybe_raise,
    omit_falsy,
    omit_none,
    path_segment,
    raise_for_response,
)
from discogs_sdk._events import RateLimit
from discogs_sdk._exceptions import (
    AuthenticationError,
    DiscogsAPIError,
    ForbiddenError,
    NotFoundError,
    RateLimitError,
    ValidationError,
)


class TestPathSegment:
    @pytest.mark.parametrize("value", ["", ".", ".."])
    def test_unsendable_segment_is_rejected(self, value):
        with pytest.raises(ValueError, match="path segment"):
            path_segment(value)

    @pytest.mark.parametrize(
        ("value", "expected"), [("a/b", "a%2Fb"), ("...", "..."), (0, "0")]
    )
    def test_other_values_are_encoded(self, value, expected):
        assert path_segment(value) == expected


class TestOmitFields:
    def test_omit_falsy_drops_every_falsy_value_and_keeps_order(self):
        fields = omit_falsy(
            sort="", page=0, per_page=None, archived=False, status="New", q="x"
        )
        assert list(fields.items()) == [("status", "New"), ("q", "x")]

    def test_omit_none_keeps_other_falsy_values_and_order(self):
        fields = omit_none(
            comments="", allow_offers=False, shipping=0, rating=None, notes="n"
        )
        assert list(fields.items()) == [
            ("comments", ""),
            ("allow_offers", False),
            ("shipping", 0),
            ("notes", "n"),
        ]


class TestBuildUrl:
    def test_simple_path(self):
        c = BaseClient(token="t")
        assert c._build_url("/releases/1") == "https://api.discogs.com/releases/1"

    def test_strips_trailing_slash_from_base(self):
        c = BaseClient(token="t", base_url="https://api.discogs.com/")
        assert c._build_url("/releases/1") == "https://api.discogs.com/releases/1"

    def test_custom_base_url(self):
        c = BaseClient(token="t", base_url="https://custom.api.com/apiX/")
        assert c._build_url("/foo") == "https://custom.api.com/apiX/foo"


class TestBuildHeaders:
    def test_includes_default_user_agent(self):
        c = BaseClient(token="t")
        headers = c._build_headers()
        assert headers["User-Agent"] == USER_AGENT

    def test_custom_user_agent(self):
        c = BaseClient(token="t", user_agent="MyApp/1.0")
        headers = c._build_headers()
        assert headers["User-Agent"] == "MyApp/1.0"

    def test_includes_auth_with_token(self):
        c = BaseClient(token="my-token")
        headers = c._build_headers()
        assert headers["Authorization"] == "Discogs token=my-token"

    def test_no_auth_without_token(self, monkeypatch):
        monkeypatch.delenv("DISCOGS_TOKEN", raising=False)
        c = BaseClient()
        headers = c._build_headers()
        assert "Authorization" not in headers

    def test_default_accept_header(self):
        c = BaseClient(token="t")
        headers = c._build_headers()
        assert headers["Accept"] == "application/vnd.discogs.v2.discogs+json"

    def test_accept_header_html(self):
        c = BaseClient(token="t", media_type="html")
        headers = c._build_headers()
        assert headers["Accept"] == "application/vnd.discogs.v2.html+json"

    def test_accept_header_plaintext(self):
        c = BaseClient(token="t", media_type="plaintext")
        headers = c._build_headers()
        assert headers["Accept"] == "application/vnd.discogs.v2.plaintext+json"

    def test_key_secret_auth(self, monkeypatch):
        monkeypatch.delenv("DISCOGS_TOKEN", raising=False)
        c = BaseClient(consumer_key="mykey", consumer_secret="mysecret")
        headers = c._build_headers()
        assert headers["Authorization"] == "Discogs key=mykey, secret=mysecret"

    def test_token_takes_precedence_over_key_secret(self):
        c = BaseClient(token="t", consumer_key="k", consumer_secret="s")
        headers = c._build_headers()
        assert headers["Authorization"] == "Discogs token=t"

    def test_oauth_headers_not_in_build_headers(self, monkeypatch):
        monkeypatch.delenv("DISCOGS_TOKEN", raising=False)
        c = BaseClient(
            consumer_key="k",
            consumer_secret="s",
            access_token="at",
            access_token_secret="ats",
        )
        headers = c._build_headers()
        # OAuth headers are per-request, not in build_headers
        assert "Authorization" not in headers

    def test_uses_oauth_property(self, monkeypatch):
        monkeypatch.delenv("DISCOGS_TOKEN", raising=False)
        c = BaseClient(
            consumer_key="k",
            consumer_secret="s",
            access_token="at",
            access_token_secret="ats",
        )
        assert c._uses_oauth is True

    def test_uses_oauth_false_for_token(self):
        c = BaseClient(token="t")
        assert c._uses_oauth is False

    def test_uses_oauth_false_for_key_secret_only(self, monkeypatch):
        monkeypatch.delenv("DISCOGS_TOKEN", raising=False)
        c = BaseClient(consumer_key="k", consumer_secret="s")
        assert c._uses_oauth is False


def test_consumer_cache_keys_isolate_each_credential_and_anonymous_requests():
    def key(**credentials):
        client = BaseClient(**credentials)
        return client._build_cache_key(
            "GET", client._build_url("/releases/352665"), "application/json"
        )

    original = key(consumer_key="ck", consumer_secret="cs")
    assert original != key(consumer_key="other", consumer_secret="cs")
    assert original != key(consumer_key="ck", consumer_secret="other")
    assert original != key()


class TestTokenResolution:
    def test_explicit_token(self):
        c = BaseClient(token="explicit")
        assert c._token == "explicit"

    def test_env_var_fallback(self, monkeypatch):
        monkeypatch.setenv("DISCOGS_TOKEN", "from-env")
        c = BaseClient()
        assert c._token == "from-env"

    def test_explicit_overrides_env(self, monkeypatch):
        monkeypatch.setenv("DISCOGS_TOKEN", "from-env")
        c = BaseClient(token="explicit")
        assert c._token == "explicit"

    def test_no_token(self, monkeypatch):
        monkeypatch.delenv("DISCOGS_TOKEN", raising=False)
        c = BaseClient()
        assert c._token is None

    def test_consumer_key_from_env(self, monkeypatch):
        monkeypatch.setenv("DISCOGS_CONSUMER_KEY", "env-key")
        monkeypatch.setenv("DISCOGS_CONSUMER_SECRET", "env-secret")
        c = BaseClient()
        assert c._consumer_key == "env-key"
        assert c._consumer_secret == "env-secret"

    def test_complete_oauth_from_env(self, monkeypatch):
        monkeypatch.setenv("DISCOGS_CONSUMER_KEY", "env-key")
        monkeypatch.setenv("DISCOGS_CONSUMER_SECRET", "env-secret")
        monkeypatch.setenv("DISCOGS_ACCESS_TOKEN", "env-at")
        monkeypatch.setenv("DISCOGS_ACCESS_TOKEN_SECRET", "env-ats")
        c = BaseClient()
        assert c._uses_oauth is True
        assert c._oauth_credentials == ("env-key", "env-secret", "env-at", "env-ats")

    def test_partial_oauth_env_does_not_authenticate(self, monkeypatch):
        monkeypatch.setenv("DISCOGS_ACCESS_TOKEN", "env-at")
        monkeypatch.setenv("DISCOGS_ACCESS_TOKEN_SECRET", "env-ats")
        c = BaseClient()
        assert "Authorization" not in c._build_headers()
        assert c._oauth_credentials is None

    def test_explicit_overrides_env_for_consumer(self, monkeypatch):
        monkeypatch.setenv("DISCOGS_CONSUMER_KEY", "env-key")
        monkeypatch.setenv("DISCOGS_CONSUMER_SECRET", "env-secret")
        c = BaseClient(consumer_key="explicit-key")
        assert c._consumer_key == "explicit-key"
        assert c._consumer_secret == "env-secret"


class TestBuildOAuthHeader:
    def test_contains_required_params(self):
        header = build_oauth_header(
            consumer_key="ck",
            consumer_secret="cs",
            token="tk",
            token_secret="ts",
        )
        assert header.startswith("OAuth ")
        assert 'oauth_consumer_key="ck"' in header
        assert "oauth_nonce=" in header
        assert 'oauth_signature_method="PLAINTEXT"' in header
        assert "oauth_timestamp=" in header
        assert 'oauth_token="tk"' in header
        assert 'oauth_signature="cs%26ts"' in header

    def test_omits_token_when_empty(self):
        header = build_oauth_header(consumer_key="ck", consumer_secret="cs")
        assert "oauth_token" not in header
        assert "oauth_verifier" not in header

    def test_includes_verifier(self):
        header = build_oauth_header(
            consumer_key="ck",
            consumer_secret="cs",
            verifier="v123",
        )
        assert 'oauth_verifier="v123"' in header

    def test_includes_callback(self):
        header = build_oauth_header(
            consumer_key="ck",
            consumer_secret="cs",
            callback="https://example.com/cb",
        )
        assert "oauth_callback=" in header

    @staticmethod
    def _signature(header: str) -> str:
        match = re.search(r'oauth_signature="([^"]*)"', header)
        assert match is not None
        return match.group(1)

    def test_signature_encodes_each_secret_before_joining(self):
        header = build_oauth_header(
            consumer_key="k",
            consumer_secret="s&e%c",
            token="t",
            token_secret="x y",
        )
        assert self._signature(header) == "s%2526e%2525c%26x%2520y"

    def test_signature_with_empty_token_secret(self):
        header = build_oauth_header(consumer_key="ck", consumer_secret="cs")
        assert self._signature(header) == "cs%26"

    def test_signature_round_trips_to_original_secrets(self):
        header = build_oauth_header(
            consumer_key="k",
            consumer_secret="s&e%c",
            token="t",
            token_secret="x y",
        )
        consumer_part, token_part = unquote(self._signature(header)).split("&")
        assert unquote(consumer_part) == "s&e%c"
        assert unquote(token_part) == "x y"

    def test_slashes_are_encoded_in_both_secrets_before_joining(self):
        header = build_oauth_header(
            consumer_key="k", consumer_secret="a/b", token="t", token_secret="c/d"
        )
        assert self._signature(header) == "a%252Fb%26c%252Fd"


class TestMaybeRaise:
    def test_2xx_passes(self):
        maybe_raise(200, {"ok": True})  # should not raise

    @pytest.mark.parametrize(
        ("status", "phrase"),
        [(101, "Switching Protocols"), (302, "Found"), (304, "Not Modified")],
    )
    def test_non_2xx_below_400_raises_with_a_fixed_message(self, status, phrase):
        page = '<a href="https://example.com/next?token=secret">moved</a>'
        with pytest.raises(DiscogsAPIError) as exc_info:
            maybe_raise(status, page)
        assert type(exc_info.value) is DiscogsAPIError
        assert exc_info.value.status_code == status
        assert exc_info.value.response_body == page
        assert str(exc_info.value) == (
            f"{status}: Unexpected status {status} ({phrase}): only a 2xx response "
            "is a success"
        )

    def test_unknown_3xx_status_is_still_named(self):
        with pytest.raises(DiscogsAPIError) as exc_info:
            maybe_raise(399, "")
        assert "399 (unknown status)" in str(exc_info.value)

    def test_401_raises_authentication_error(self):
        with pytest.raises(AuthenticationError) as exc_info:
            maybe_raise(401, {"message": "Unauthorized"})
        assert exc_info.value.status_code == 401
        assert "Unauthorized" in str(exc_info.value)

    def test_403_raises_forbidden_error(self):
        with pytest.raises(ForbiddenError) as exc_info:
            maybe_raise(403, {"message": "Forbidden"})
        assert exc_info.value.status_code == 403
        assert "Forbidden" in str(exc_info.value)

    def test_404_raises_not_found(self):
        with pytest.raises(NotFoundError) as exc_info:
            maybe_raise(404, {"message": "Not Found"})
        assert exc_info.value.status_code == 404

    def test_422_raises_validation_error(self):
        with pytest.raises(ValidationError) as exc_info:
            maybe_raise(422, {"message": "Invalid rating"})
        assert exc_info.value.status_code == 422

    def test_429_raises_rate_limit(self):
        with pytest.raises(RateLimitError) as exc_info:
            maybe_raise(429, {"message": "Rate limited"})
        assert exc_info.value.status_code == 429
        assert exc_info.value.retry_after is None
        assert exc_info.value.retry_after_seconds is None

    def test_429_with_retry_after(self):
        with pytest.raises(RateLimitError) as exc_info:
            maybe_raise(429, {"message": "Rate limited"}, retry_after="30")
        assert exc_info.value.retry_after == "30"
        assert exc_info.value.retry_after_seconds == 30.0

    def test_500_raises_generic_api_error(self):
        with pytest.raises(DiscogsAPIError) as exc_info:
            maybe_raise(500, {"message": "Internal Server Error"})
        assert exc_info.value.status_code == 500

    def test_dict_body_extracts_message(self):
        with pytest.raises(DiscogsAPIError) as exc_info:
            maybe_raise(400, {"message": "Bad Request"})
        assert "Bad Request" in str(exc_info.value)

    def test_string_body_passed_through(self):
        with pytest.raises(DiscogsAPIError) as exc_info:
            maybe_raise(400, "raw error text")
        assert "raw error text" in str(exc_info.value)
        assert exc_info.value.response_body == "raw error text"

    def test_attributes_set(self):
        body = {"message": "test"}
        with pytest.raises(DiscogsAPIError) as exc_info:
            maybe_raise(418, body)
        assert exc_info.value.status_code == 418
        assert exc_info.value.response_body == body

    @pytest.mark.parametrize("status_code", [400, 401, 403, 404, 422, 429, 500])
    def test_request_context_reaches_every_error(self, status_code):
        with pytest.raises(DiscogsAPIError) as exc_info:
            maybe_raise(
                status_code,
                {},
                method="DELETE",
                url="https://api.discogs.com/marketplace/listings/1",
                ratelimit=RateLimit(60, 14, 46),
            )
        assert exc_info.value.method == "DELETE"
        assert exc_info.value.url == "https://api.discogs.com/marketplace/listings/1"
        assert exc_info.value.ratelimit == RateLimit(60, 14, 46)


class TestRaiseForResponse:
    @pytest.mark.parametrize("status", [302, 500])
    def test_json_nested_too_deep_is_kept_as_text(self, status):
        body = "[" * 200_000
        request = httpx2.Request("GET", "https://api.discogs.com/releases/1")
        response = httpx2.Response(status, text=body, request=request)
        with pytest.raises(DiscogsAPIError) as exc_info:
            raise_for_response(response)
        assert exc_info.value.status_code == status
        assert exc_info.value.response_body == body

    def test_invalid_utf8_after_charset_failure_keeps_the_readable_text(
        self, respx_mock
    ):
        url = "https://api.discogs.com/releases/352665"
        respx_mock.get("/releases/352665").respond(
            502,
            content=b"bad \xff gateway",
            headers={"Content-Type": "text/plain; charset=base64"},
        )
        with httpx2.Client() as client, pytest.raises(DiscogsAPIError) as error:
            raise_for_response(client.get(url))
        assert error.value.status_code == 502
        assert error.value.response_body == "bad \ufffd gateway"

    @pytest.mark.parametrize("status", [302, 500])
    @pytest.mark.parametrize("charset", ["utf-16", "base64"])
    def test_body_its_charset_cannot_decode_is_read_as_utf8(self, status, charset):
        request = httpx2.Request("GET", "https://api.discogs.com/releases/1")
        response = httpx2.Response(
            status,
            content=b"Moved",
            headers={"Content-Type": f"text/html; charset={charset}"},
            request=request,
        )
        with pytest.raises(DiscogsAPIError) as exc_info:
            raise_for_response(response)
        assert exc_info.value.status_code == status
        assert exc_info.value.response_body == "Moved"


def test_failed_request_url_uses_the_fallback_only_without_a_request():
    url = "https://api.discogs.com/releases/352665"
    request = httpx2.Request("GET", url, params={"curr_abbr": "USD"})
    error = httpx2.ConnectError("offline", request=request)
    assert failed_request_url(error, url) == f"{url}?curr_abbr=USD"
    assert failed_request_url(httpx2.ConnectError("offline"), url) == url


class TestErrorMessage:
    """``str(exc)`` is a bounded summary; ``response_body`` keeps the original."""

    @pytest.mark.parametrize(
        "body",
        [{"message": None}, {"message": {"nested": 1}}, {"message": ""}],
        ids=["none", "nested", "empty"],
    )
    def test_non_string_or_empty_message_falls_back_to_body(self, body):
        with pytest.raises(DiscogsAPIError) as exc_info:
            maybe_raise(400, body)
        assert str(exc_info.value) == f"400: {body}"
        assert exc_info.value.response_body == body

    def test_message_at_limit_is_unchanged(self):
        message = "x" * MAX_ERROR_MESSAGE_LENGTH
        with pytest.raises(DiscogsAPIError) as exc_info:
            maybe_raise(400, {"message": message})
        assert exc_info.value.args[0] == message

    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            ({"message": "y" * 600}, "y" * 499 + "…"),
            ({"x": "y" * 600}, "{'x': '" + "y" * 492 + "…"),
            ("y" * 600, "y" * 499 + "…"),
        ],
        ids=["message", "dict-without-message", "text"],
    )
    def test_oversized_message_is_truncated(self, body, expected):
        with pytest.raises(DiscogsAPIError) as exc_info:
            maybe_raise(502, body)
        message = exc_info.value.args[0]
        assert MAX_ERROR_MESSAGE_LENGTH == 500
        assert len(message) == 500
        assert message == expected
        assert str(exc_info.value) == f"502: {message}"
        assert exc_info.value.response_body == body

    def test_oversized_429_keeps_retry_after(self):
        body = {"message": "slow down " * 60}
        with pytest.raises(RateLimitError) as exc_info:
            maybe_raise(429, body, retry_after="30")
        assert len(exc_info.value.args[0]) == 500
        assert exc_info.value.args[0].endswith("…")
        assert exc_info.value.retry_after == "30"
        assert exc_info.value.status_code == 429
        assert exc_info.value.response_body == body


def test_pacing_wait_reaches_zero_at_the_deadline_and_stays_there(
    monkeypatch, respx_mock
):
    now = 100.0
    monkeypatch.setattr("discogs_sdk._base_client._clock", lambda: now)
    client = BaseClient(token="t", pace_requests=True)
    respx_mock.get("/releases/352665").respond(429, headers={"Retry-After": "2"})
    with httpx2.Client() as http:
        client._note_allowance(http.get(client._build_url("/releases/352665")))

    now += 1
    assert client._pacing_wait() == 1
    now += 1
    assert client._pacing_wait() == 0
    now += 1
    assert client._pacing_wait() == 0


class TestRetryDelay:
    def test_exponential_backoff(self):
        c = BaseClient(token="t")
        d0 = c._retry_delay(0)
        d1 = c._retry_delay(1)
        d2 = c._retry_delay(2)
        assert 1.0 <= d0 < 2.0  # 2^0 + random [0,1)
        assert 2.0 <= d1 < 3.0  # 2^1 + random [0,1)
        assert 4.0 <= d2 < 5.0  # 2^2 + random [0,1)

    def test_max_capped_at_60(self):
        c = BaseClient(token="t")
        d = c._retry_delay(10)  # 2^10 = 1024, but capped at 60
        assert 60.0 <= d < 61.0

    def test_retry_after_overrides(self):
        c = BaseClient(token="t")
        d = c._retry_delay(0, retry_after="42")
        assert d == 42.0

    def test_invalid_retry_after_falls_back(self):
        c = BaseClient(token="t")
        d = c._retry_delay(0, retry_after="not-a-number")
        assert 1.0 <= d < 2.0

    @pytest.mark.parametrize("value", ["-1", "nan", "inf"])
    def test_unusable_number_falls_back(self, value):
        c = BaseClient(token="t")
        d = c._retry_delay(0, retry_after=value)
        assert 1.0 <= d < 2.0

    @pytest.mark.parametrize(("value", "expected"), [("0", 0.0), ("2.5", 2.5)])
    def test_seconds_honoured_exactly(self, value, expected):
        c = BaseClient(token="t")
        assert c._retry_delay(0, retry_after=value) == expected

    def test_future_http_date(self):
        c = BaseClient(token="t")
        when = datetime.now(UTC) + timedelta(seconds=30)
        d = c._retry_delay(0, retry_after=format_datetime(when, usegmt=True))
        assert 28.0 < d <= 30.0  # header has whole-second resolution

    def test_past_http_date_is_zero(self):
        c = BaseClient(token="t")
        d = c._retry_delay(0, retry_after="Wed, 21 Oct 2015 07:28:00 GMT")
        assert d == 0.0

    def test_unknown_zone_http_date_read_as_utc(self):
        c = BaseClient(token="t")
        when = datetime.now(UTC) + timedelta(seconds=30)
        value = format_datetime(when.replace(tzinfo=None))  # naive -> "-0000"
        assert 28.0 < c._retry_delay(0, retry_after=value) <= 30.0

    @pytest.mark.parametrize(
        "value",
        [
            "Wed, 99 Foo 2026 07:28:00 GMT",
            "Wed, 21 Oct 99999999999999999999 07:28:00 GMT",  # OverflowError
            "Wed, 21 Oct 2026 07:28:00 +9999999999999999999",  # OverflowError
        ],
    )
    def test_malformed_http_date_falls_back(self, value):
        c = BaseClient(token="t")
        d = c._retry_delay(0, retry_after=value)
        assert 1.0 <= d < 2.0

    def test_max_retries_default(self):
        c = BaseClient(token="t")
        assert c.max_retries == 3

    def test_max_retries_custom(self):
        c = BaseClient(token="t", max_retries=5)
        assert c.max_retries == 5

    @pytest.mark.parametrize("value", [-1, -100])
    def test_negative_max_retries_rejected(self, value):
        with pytest.raises(ValueError, match="max_retries"):
            BaseClient(token="t", max_retries=value)

    def test_max_retries_zero_allowed(self):
        assert BaseClient(token="t", max_retries=0).max_retries == 0


class TestBuildOAuthHeaderForRequest:
    def test_returns_oauth_header(self, monkeypatch):
        monkeypatch.delenv("DISCOGS_TOKEN", raising=False)
        c = BaseClient(
            consumer_key="ck",
            consumer_secret="cs",
            access_token="at",
            access_token_secret="ats",
        )
        header = c._build_oauth_header_for_request()
        assert header.startswith("OAuth ")
        assert 'oauth_consumer_key="ck"' in header
        assert 'oauth_token="at"' in header
        assert 'oauth_signature="cs%26ats"' in header
        assert "oauth_verifier" not in header

    def test_raises_when_oauth_is_not_the_selected_mode(self):
        c = BaseClient(token="t")
        with pytest.raises(ValueError):
            c._build_oauth_header_for_request()


class TestIncompleteCredentials:
    """An explicitly selected mode must not silently degrade to another one."""

    @pytest.mark.parametrize(
        ("credentials", "missing"),
        [
            (
                {"access_token": "at", "access_token_secret": "ats"},
                "consumer_key, consumer_secret",
            ),
            (
                {"consumer_key": "ck", "access_token": "at"},
                "access_token_secret, consumer_secret",
            ),
            (
                {
                    "consumer_key": "ck",
                    "consumer_secret": "cs",
                    "access_token_secret": "ats",
                },
                "access_token",
            ),
        ],
    )
    def test_incomplete_explicit_oauth_names_missing_credentials(
        self, monkeypatch, credentials, missing
    ):
        monkeypatch.setenv("DISCOGS_TOKEN", "unrelated")
        with pytest.raises(ValueError, match=rf"OAuth.*\b{missing}\b.*missing"):
            BaseClient(**credentials)

    @pytest.mark.parametrize(
        ("credentials", "missing"),
        [
            ({"consumer_key": "ck"}, "consumer_secret"),
            ({"consumer_secret": "cs"}, "consumer_key"),
        ],
    )
    def test_incomplete_explicit_consumer_names_missing_credential(
        self, credentials, missing
    ):
        with pytest.raises(ValueError, match=rf"Consumer.*\b{missing}\b.*missing"):
            BaseClient(**credentials)

    @pytest.mark.parametrize(
        ("credentials", "names"),
        [
            ({"token": ""}, "token"),
            ({"consumer_key": ""}, "consumer_key"),
            ({"consumer_secret": ""}, "consumer_secret"),
            (
                {"consumer_key": "", "consumer_secret": ""},
                "consumer_key, consumer_secret",
            ),
            ({"access_token": ""}, "access_token"),
            ({"access_token_secret": ""}, "access_token_secret"),
            (
                {"access_token": "", "access_token_secret": ""},
                "access_token, access_token_secret",
            ),
            # An empty credential is rejected even beside a complete set.
            ({"token": "", "consumer_key": "ck", "consumer_secret": "cs"}, "token"),
            ({"token": "t", "access_token": ""}, "access_token"),
        ],
    )
    def test_empty_explicit_credential_raises(self, monkeypatch, credentials, names):
        monkeypatch.setenv("DISCOGS_TOKEN", "env-token")
        monkeypatch.setenv("DISCOGS_CONSUMER_KEY", "env-ck")
        monkeypatch.setenv("DISCOGS_CONSUMER_SECRET", "env-cs")
        monkeypatch.setenv("DISCOGS_ACCESS_TOKEN", "env-at")
        monkeypatch.setenv("DISCOGS_ACCESS_TOKEN_SECRET", "env-ats")
        with pytest.raises(
            ValueError, match=f"^Empty credentials? passed: {names}\\."
        ) as exc:
            BaseClient(**credentials)
        assert "env-" not in str(exc.value)

    def test_empty_environment_variable_counts_as_unset(self, monkeypatch):
        monkeypatch.setenv("DISCOGS_TOKEN", "")
        monkeypatch.setenv("DISCOGS_CONSUMER_KEY", "env-ck")
        monkeypatch.setenv("DISCOGS_CONSUMER_SECRET", "env-cs")
        assert BaseClient()._auth_mode == "consumer"

    def test_empty_environment_half_is_reported_missing(self, monkeypatch):
        monkeypatch.setenv("DISCOGS_CONSUMER_SECRET", "")
        with pytest.raises(ValueError, match="consumer_secret is missing"):
            BaseClient(consumer_key="ck")
