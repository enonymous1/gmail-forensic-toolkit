"""Tests for pagination, retries, labels, and batchModify."""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest
from googleapiclient.errors import HttpError

from gmail_toolkit.gmail_api import (
    batch_get_messages,
    execute_with_retry,
    get_or_create_label,
    list_message_ids,
    modify_messages,
)
from tests.conftest import FakeService, make_payload


def _http_error(status: int) -> HttpError:
    return HttpError(SimpleNamespace(status=status, reason="error"), b"error")


def _http_error_with_reason(status: int, reason: str) -> HttpError:
    content = json.dumps(
        {
            "error": {
                "details": [
                    {
                        "reason": reason,
                        "domain": "usageLimits",
                        "message": "Quota exceeded",
                    }
                ]
            }
        }
    ).encode()
    return HttpError(SimpleNamespace(status=status, reason="error"), content)


def test_list_message_ids_pages_and_truncates():
    service = FakeService(
        pages={
            None: {"messages": [{"id": "a"}, {"id": "b"}], "nextPageToken": "p2"},
            "p2": {"messages": [{"id": "c"}]},
        }
    )
    assert list_message_ids(service) == ["a", "b", "c"]
    assert list_message_ids(service, max_results=2) == ["a", "b"]
    assert list_message_ids(service, max_results=0) == []


def test_list_message_ids_truncates_oversized_page_and_stops_on_repeat():
    # A page larger than the budget must not overshoot max_results, and a
    # page token that repeats must end the listing instead of looping.
    oversized = FakeService(
        pages={None: {"messages": [{"id": "a"}, {"id": "b"}, {"id": "c"}]}}
    )
    assert list_message_ids(oversized, max_results=2) == ["a", "b"]
    looping = FakeService(
        pages={
            None: {"messages": [{"id": "a"}], "nextPageToken": "p"},
            "p": {"messages": [{"id": "b"}], "nextPageToken": "p"},
        }
    )
    assert list_message_ids(looping) == ["a", "b"]


def test_execute_with_retry_retries_transient_then_succeeds():
    attempts = {"count": 0}

    def flaky():
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise _http_error(503)
        return "ok"

    assert execute_with_retry(flaky, sleep=lambda _seconds: None) == "ok"
    assert attempts["count"] == 3


def test_execute_with_retry_retries_rate_limit_403_then_succeeds():
    attempts = {"count": 0}

    def flaky():
        attempts["count"] += 1
        if attempts["count"] < 2:
            raise _http_error_with_reason(403, "rateLimitExceeded")
        return "ok"

    assert execute_with_retry(flaky, sleep=lambda _seconds: None) == "ok"
    assert attempts["count"] == 2


def test_execute_with_retry_does_not_retry_other_403():
    attempts = {"count": 0}

    def denied():
        attempts["count"] += 1
        raise _http_error_with_reason(403, "insufficientPermissions")

    with pytest.raises(HttpError):
        execute_with_retry(denied, sleep=lambda _seconds: None)
    assert attempts["count"] == 1


def test_execute_with_retry_does_not_retry_403_without_json_body():
    attempts = {"count": 0}

    def denied():
        attempts["count"] += 1
        raise _http_error(403)

    with pytest.raises(HttpError):
        execute_with_retry(denied, sleep=lambda _seconds: None)
    assert attempts["count"] == 1


def test_execute_with_retry_retries_socket_timeout_then_succeeds():
    """A timeout that never produced a response is retried, not fatal."""
    attempts = {"count": 0}

    def flaky():
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise TimeoutError("The read operation timed out")
        return "ok"

    assert execute_with_retry(flaky, sleep=lambda _seconds: None) == "ok"
    assert attempts["count"] == 3


def test_execute_with_retry_retries_connection_error_then_succeeds():
    attempts = {"count": 0}

    def flaky():
        attempts["count"] += 1
        if attempts["count"] < 2:
            raise ConnectionError("Connection reset by peer")
        return "ok"

    assert execute_with_retry(flaky, sleep=lambda _seconds: None) == "ok"
    assert attempts["count"] == 2


def test_execute_with_retry_reraises_persistent_network_error():
    def failing():
        raise TimeoutError("The read operation timed out")

    with pytest.raises(TimeoutError):
        execute_with_retry(failing, sleep=lambda _seconds: None)


def test_execute_with_retry_does_not_retry_client_errors():
    def failing():
        raise _http_error(404)

    with pytest.raises(HttpError):
        execute_with_retry(failing, sleep=lambda _seconds: None)


def test_execute_with_retry_logs_success_with_operation_and_duration(caplog):
    """A successful call logs the operation and how long it took."""
    caplog.set_level(logging.DEBUG, logger="gmail_toolkit.gmail_api")
    result = execute_with_retry(
        lambda: "ok", sleep=lambda _seconds: None, operation="settings.filters.list"
    )
    assert result == "ok"
    assert any(
        "settings.filters.list" in record.getMessage()
        and "succeeded" in record.getMessage()
        and record.levelname == "DEBUG"
        for record in caplog.records
    )


def test_execute_with_retry_logs_final_failure_with_operation(caplog):
    """A call that fails after retries logs the operation and attempts."""
    caplog.set_level(logging.DEBUG, logger="gmail_toolkit.gmail_api")

    def failing():
        raise _http_error(503)

    with pytest.raises(HttpError):
        execute_with_retry(
            failing, sleep=lambda _seconds: None, operation="labels.patch"
        )
    assert any(
        "labels.patch" in record.getMessage()
        and "failed after 3 attempt(s)" in record.getMessage()
        and record.levelname == "WARNING"
        for record in caplog.records
    )


def test_execute_with_retry_logs_nothing_without_operation(caplog):
    """Without an operation label there is no per-call record."""
    caplog.set_level(logging.DEBUG, logger="gmail_toolkit.gmail_api")
    assert execute_with_retry(lambda: "ok", sleep=lambda _seconds: None) == "ok"
    assert caplog.records == []


def test_list_filters_logs_operation_name(caplog):
    """The filters list wrapper logs under its Gmail method name."""
    caplog.set_level(logging.DEBUG, logger="gmail_toolkit.gmail_api")
    service = FakeService(filters=[{"id": "f1", "criteria": {}, "action": {}}])
    from gmail_toolkit.gmail_api import list_filters

    assert list_filters(service) == [{"id": "f1", "criteria": {}, "action": {}}]
    assert any(
        "settings.filters.list" in record.getMessage()
        and "succeeded" in record.getMessage()
        for record in caplog.records
    )


def test_list_labels_returns_all_without_page_token():
    """labels.list takes no pageToken (discovery doc lists only userId).

    Regression test for the 2.46.0 live crash: list_labels routed
    through the pagination helper, which passed pageToken, and the
    real client raised TypeError — while the lenient fake passed.
    """
    from gmail_toolkit.gmail_api import list_labels

    service = FakeService(labels=[{"id": "L1", "name": "A"}, {"id": "L2", "name": "B"}])
    assert list_labels(service) == [
        {"id": "L1", "name": "A"},
        {"id": "L2", "name": "B"},
    ]


def test_list_labels_logs_operation_name(caplog):
    """The labels list wrapper logs under its Gmail method name."""
    caplog.set_level(logging.DEBUG, logger="gmail_toolkit.gmail_api")
    from gmail_toolkit.gmail_api import list_labels

    service = FakeService(labels=[{"id": "L1", "name": "A"}])
    assert list_labels(service) == [{"id": "L1", "name": "A"}]
    assert any(
        "labels.list" in record.getMessage() and "succeeded" in record.getMessage()
        for record in caplog.records
    )


def test_get_or_create_label_reuses_existing_and_creates_missing():
    service = FakeService(labels=[{"id": "label-1", "name": "Archive-Brands/X"}])
    assert get_or_create_label(service, "archive-brands/x") == "label-1"
    assert service.labels_api.created == []
    assert get_or_create_label(service, "Archive-Brands/Y") == "label-new"
    assert service.labels_api.created[0]["name"] == "Archive-Brands/Y"


def test_modify_messages_chunks_and_counts():
    service = FakeService()
    ids = [f"msg-{index}" for index in range(5)]
    assert modify_messages(service, ids, ["L1"], ["INBOX"], chunk_size=2) == 5
    assert [
        call["body"]["ids"] for call in service.messages_api.batch_modify_calls
    ] == [
        ["msg-0", "msg-1"],
        ["msg-2", "msg-3"],
        ["msg-4"],
    ]
    assert modify_messages(service, []) == 0
    assert service.messages_api.batch_modify_calls.__len__() == 3


def test_batch_get_retries_failed_request_only() -> None:
    first = make_payload(message_id="m1", subject="First")
    second = make_payload(message_id="m2", subject="Second")
    service = FakeService(
        messages={"m1": first, "m2": second},
        get_fail_once={"m1": _http_error(429)},
    )
    assert batch_get_messages(service, ["m1", "m2"]) == [first, second]
    # m1 was fetched twice (failed once, retried); m2 only once, and
    # the results stay in request order.
    assert service.messages_api.get_calls == ["m1", "m2", "m1"]


def test_batch_get_retries_rate_limit_403() -> None:
    first = make_payload(message_id="m1", subject="First")
    service = FakeService(
        messages={"m1": first},
        get_fail_once={"m1": _http_error_with_reason(403, "rateLimitExceeded")},
    )
    assert batch_get_messages(service, ["m1"]) == [first]
    assert service.messages_api.get_calls == ["m1", "m1"]


def test_batch_get_retry_exhaustion_raises(caplog) -> None:
    service = FakeService(
        messages={"m1": make_payload(message_id="m1")},
        get_errors={"m1": _http_error(429)},
    )
    with pytest.raises(HttpError):
        batch_get_messages(service, ["m1"])
    # Three attempts (the retry budget), all for the failed request.
    assert service.messages_api.get_calls == ["m1", "m1", "m1"]
    assert any(
        "Batch fetch failed for message 'm1'" in record.message
        for record in caplog.records
    )


def test_batch_get_non_retryable_error_not_retried(caplog) -> None:
    service = FakeService(
        messages={"m1": make_payload(message_id="m1")},
        get_fail_once={"m1": _http_error(400)},
    )
    with pytest.raises(HttpError):
        batch_get_messages(service, ["m1"])
    assert service.messages_api.get_calls == ["m1"]
    assert any(
        "Batch fetch failed for message 'm1'" in record.message
        for record in caplog.records
    )
