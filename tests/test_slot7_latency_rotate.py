import urllib.error
from unittest.mock import MagicMock

import pytest

import slot7_latency_rotate


@pytest.mark.parametrize("status", [429])
def test_verify_egress_429_returns_five_tuple_and_unpacks(
    monkeypatch, status
):
    trace = MagicMock()
    trace.__enter__.return_value.read.return_value = b"loc=US\ncolo=SJC\n"
    error = urllib.error.HTTPError(
        "https://chatgpt.com/backend-api/sentinel/chat-requirements",
        status,
        "rate limited",
        {},
        None,
    )
    monkeypatch.setattr(
        slot7_latency_rotate.PROXY_OPENER,
        "open",
        MagicMock(side_effect=[trace, error]),
    )

    result = slot7_latency_rotate.verify_egress()
    assert isinstance(result, tuple)
    assert len(result) == 5
    ok, loc, colo, actual_status, reason = result
    assert (ok, loc, colo, actual_status, reason) == (
        False, "US", "SJC", status, "chat-requirements HTTP 429"
    )


@pytest.mark.parametrize("status", [403])
def test_verify_egress_403_returns_five_tuple_and_unpacks(
    monkeypatch, status
):
    trace = MagicMock()
    trace.__enter__.return_value.read.return_value = b"loc=US\ncolo=SJC\n"
    error = urllib.error.HTTPError(
        "https://chatgpt.com/backend-api/sentinel/chat-requirements",
        status,
        "forbidden",
        {},
        None,
    )
    monkeypatch.setattr(
        slot7_latency_rotate.PROXY_OPENER,
        "open",
        MagicMock(side_effect=[trace, error]),
    )

    result = slot7_latency_rotate.verify_egress()
    assert isinstance(result, tuple)
    assert len(result) == 5
    ok, loc, colo, actual_status, reason = result
    assert (ok, loc, colo, actual_status, reason) == (
        False, "US", "SJC", status, "chat-requirements HTTP 403"
    )
