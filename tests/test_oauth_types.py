"""The OAuth result types must not show credentials in their representation."""

from __future__ import annotations

import pytest

from discogs_sdk.oauth import AccessToken, RequestToken

REQUEST_TOKEN = RequestToken(
    authorize_url="https://discogs.com/oauth/authorize?oauth_token=req-token",
    oauth_token_secret="req-secret",
    oauth_token="req-token",
)
ACCESS_TOKEN = AccessToken(oauth_token="acc-token", oauth_token_secret="acc-secret")


@pytest.mark.parametrize("render", [repr, str])
@pytest.mark.parametrize(
    ("token", "values"),
    [
        (REQUEST_TOKEN, ["req-token", "req-secret", "oauth/authorize"]),
        (ACCESS_TOKEN, ["acc-token", "acc-secret"]),
    ],
    ids=["request_token", "access_token"],
)
def test_representation_hides_credentials(token, values, render):
    text = render(token)

    assert text.startswith(type(token).__name__)
    for value in values:
        assert value not in text


def test_fields_stay_readable_and_comparable():
    assert REQUEST_TOKEN.oauth_token == "req-token"
    assert REQUEST_TOKEN.oauth_token_secret == "req-secret"
    assert REQUEST_TOKEN.authorize_url.endswith("oauth_token=req-token")
    assert ACCESS_TOKEN.oauth_token == "acc-token"
    assert ACCESS_TOKEN.oauth_token_secret == "acc-secret"
    assert AccessToken("acc-token", "acc-secret") == ACCESS_TOKEN
    assert AccessToken("acc-token", "other-secret") != ACCESS_TOKEN
