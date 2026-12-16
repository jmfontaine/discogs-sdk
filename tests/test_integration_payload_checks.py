"""The live read-only checks must fail when Discogs changes what it sends.

These run the integration test bodies against HTTP mocks, to prove each one
sends its request and rejects a body that is not the shape it pins.
"""

from __future__ import annotations

import pydantic
import pytest
import respx
from _pytest.outcomes import Failed, Skipped

from discogs_sdk import Discogs

# Import the module, never its classes: a Test* class imported here would be
# collected again in this file, without the integration marker.
from tests.integration import test_subresources as subresources
from tests.integration.conftest import RELEASE_ID

PRICE_SUGGESTIONS_PATH = f"/marketplace/price_suggestions/{RELEASE_ID}"
STATS_PATH = f"/releases/{RELEASE_ID}/stats"
NO_SELLER_SETTINGS = {"message": "You must fill out your seller settings first."}


@pytest.fixture
def client():
    with Discogs(token="test-token") as discogs:
        yield discogs


def check_price_suggestions(client) -> None:
    subresources.TestReleasePriceSuggestions().test_get_price_suggestions(client)


def check_stats(client) -> None:
    subresources.TestReleaseStats().test_get_release_stats(client)


class TestPriceSuggestionsCheck:
    @pytest.mark.parametrize(
        "body",
        [
            {
                "Mint (M)": {"currency": "USD", "value": 14.3191391},
                "Very Good Plus (VG+)": {"currency": "USD", "value": 9.7973057},
            },
            {},
        ],
        ids=["prices", "empty"],
    )
    def test_sends_its_request_and_accepts_valid_bodies(self, client, respx_mock, body):
        route = respx_mock.get(PRICE_SUGGESTIONS_PATH).mock(
            return_value=respx.MockResponse(200, json=body)
        )
        check_price_suggestions(client)
        assert route.call_count == 1

    @pytest.mark.parametrize(
        "condition",
        [
            {"currency": "USD"},
            {"value": 9.79},
            {"currency": "USD", "value": "cheap"},
            "9.79 USD",
        ],
        ids=["no-value", "no-currency", "value-not-a-number", "not-an-object"],
    )
    def test_rejects_a_condition_that_is_not_a_price(
        self, client, respx_mock, condition
    ):
        respx_mock.get(PRICE_SUGGESTIONS_PATH).mock(
            return_value=respx.MockResponse(200, json={"Mint (M)": condition})
        )
        with pytest.raises(pydantic.ValidationError):
            check_price_suggestions(client)

    @pytest.mark.parametrize(
        ("github_actions", "outcome"),
        [(None, Skipped), ("true", Failed)],
        ids=["local", "github_actions"],
    )
    def test_missing_seller_settings(
        self, client, respx_mock, monkeypatch, github_actions, outcome
    ):
        if github_actions is None:
            monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
        else:
            monkeypatch.setenv("GITHUB_ACTIONS", github_actions)
        respx_mock.get(PRICE_SUGGESTIONS_PATH).mock(
            return_value=respx.MockResponse(404, json=NO_SELLER_SETTINGS)
        )
        # Catch both so an unexpected skip on Actions fails this test.
        with pytest.raises((Skipped, Failed), match="seller settings") as stopped:
            check_price_suggestions(client)
        assert stopped.type is outcome

    def test_other_not_found_fails(self, client, respx_mock):
        respx_mock.get(PRICE_SUGGESTIONS_PATH).mock(
            return_value=respx.MockResponse(404, json={"message": "Release not found."})
        )
        with pytest.raises(AssertionError):
            check_price_suggestions(client)


class TestStatsCheck:
    def test_accepts_the_recorded_live_shape(self, client, respx_mock):
        route = respx_mock.get(STATS_PATH).mock(
            return_value=respx.MockResponse(200, json={"is_offensive": False})
        )
        check_stats(client)
        assert route.call_count == 1

    @pytest.mark.parametrize(
        "body",
        [
            {},
            {"num_have": 2315, "num_want": 467},
            {"is_offensive": False, "num_have": 2315, "num_want": 467},
            {"is_offensive": None},
        ],
        ids=["empty", "documented-shape", "extra-keys", "flag-not-a-bool"],
    )
    def test_rejects_any_other_shape(self, client, respx_mock, body):
        respx_mock.get(STATS_PATH).mock(return_value=respx.MockResponse(200, json=body))
        with pytest.raises(AssertionError):
            check_stats(client)
