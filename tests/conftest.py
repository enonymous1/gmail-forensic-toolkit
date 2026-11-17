"""Shared fixtures: a fake Gmail service and synthetic message payloads."""

from __future__ import annotations

import base64
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from googleapiclient.errors import HttpError

from gmail_toolkit import gmail_api


@pytest.fixture(autouse=True)
def _no_auto_log(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Per-run log files stay off for the suite.

    The CLI writes one log file per run under logs/ unless
    GMAIL_AUTO_LOG=0, and the tests invoke real CLI commands from
    the repo root — without this, every CLI test would leave a file
    behind. Tests for the auto-log behaviour itself set the variable
    back to "1" and chdir into a tmp dir.

    The same fixture clears the process-wide quota limiter: a CLI
    test installs a real one, and without the reset it would pace
    the rest of the suite for real (the limiter's clock is wall
    time). Tests that need a limiter install their own (fake-clock)
    one.
    """
    monkeypatch.setenv("GMAIL_AUTO_LOG", "0")
    gmail_api._QUOTA_LIMITER = None
    yield
    gmail_api._QUOTA_LIMITER = None


def encode_body(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii")


def make_payload(
    *,
    message_id: str = "msg-1",
    rfc_message_id: str | None = "<msg-1@example.com>",
    subject: str = "Security alert: meeting invite",
    sender: str = "Fictional Sender <sender@example.com>",
    date: str = "Mon, 21 Jul 2026 10:00:00 -0400",
    to: str = "recipient@example.com",
    extra_headers: list[dict[str, str]] | None = None,
    html: str = "<html><body><h1>Hello</h1>"
    "<img src='https://tracker.example/pixel.gif' width='1' height='1'>"
    "<a href='https://t.co/abc'>link</a></body></html>",
    plain: str = "Hello",
    label_ids: list[str] | None = None,
) -> dict[str, Any]:
    headers = [
        {"name": "Subject", "value": subject},
        {"name": "From", "value": sender},
        {"name": "Date", "value": date},
        {"name": "To", "value": to},
    ]
    if rfc_message_id is not None:
        headers.append({"name": "Message-ID", "value": rfc_message_id})
    headers.extend(extra_headers or [])
    return {
        "id": message_id,
        "labelIds": label_ids or ["INBOX"],
        "payload": {
            "mimeType": "multipart/alternative",
            "headers": headers,
            "parts": [
                {
                    "mimeType": "text/plain",
                    "body": {"data": encode_body(plain)},
                },
                {
                    "mimeType": "text/html",
                    "body": {"data": encode_body(html)},
                },
            ],
        },
    }


class _Request:
    def __init__(self, result: Any, error: Exception | None = None) -> None:
        self._result = result
        self._error = error

    def execute(self) -> Any:
        if self._error is not None:
            raise self._error
        return self._result


class FakeMessages:
    """Records list/get/batchModify calls; pages are keyed by pageToken.

    ``pages_by_query`` maps a search query to its own pageToken-keyed
    pages, so a test can give different senders different results;
    a query not in it falls back to ``pages``. ``pages_by_label_ids``
    does the same keyed by the labelIds tuple, for listing the
    messages under one label. ``list_errors`` maps
    a query to the exception its list call raises, and
    ``batch_modify_errors`` maps a chunk's first message id to the
    exception its batchModify raises (stable across retries, which
    re-send the same chunk).
    """

    def __init__(
        self,
        pages: dict[str | None, dict[str, Any]] | None = None,
        messages: dict[str, dict[str, Any]] | None = None,
        raw_messages: dict[str, str] | None = None,
        pages_by_query: (dict[str, dict[str | None, dict[str, Any]]] | None) = None,
        pages_by_label_ids: (
            dict[tuple[str, ...], dict[str | None, dict[str, Any]]] | None
        ) = None,
        list_errors: dict[str, Exception] | None = None,
        batch_modify_errors: dict[str, Exception] | None = None,
        get_errors: dict[str, Exception] | None = None,
        get_fail_once: dict[str, Exception] | None = None,
        list_fail_once: dict[str, Exception] | None = None,
    ) -> None:
        self.pages = pages or {None: {"messages": []}}
        self.messages = messages or {}
        # id -> base64url raw payload, returned when get(format="raw").
        self.raw_messages = raw_messages or {}
        self.pages_by_query = pages_by_query or {}
        self.pages_by_label_ids = pages_by_label_ids or {}
        self.list_errors = list_errors or {}
        self.batch_modify_errors = batch_modify_errors or {}
        # get_errors fails every get for the id; get_fail_once fails
        # the first get, then the id is removed and later gets succeed.
        self.get_errors = get_errors or {}
        self.get_fail_once = dict(get_fail_once or {})
        # list_fail_once fails the first list for the query, then the
        # query is removed and later lists succeed.
        self.list_fail_once = dict(list_fail_once or {})
        self.list_calls: list[dict[str, Any]] = []
        self.get_calls: list[str] = []
        self.batch_modify_calls: list[dict[str, Any]] = []

    def list(self, **kwargs: Any) -> _Request:
        self.list_calls.append(kwargs)
        query = kwargs.get("q")
        if query in self.list_errors:
            return _Request(None, error=self.list_errors[query])
        once = self.list_fail_once.pop(query, None)
        if once is not None:
            return _Request(None, error=once)
        label_ids = kwargs.get("labelIds")
        if label_ids is not None:
            label_pages = self.pages_by_label_ids.get(tuple(label_ids))
            if label_pages is not None:
                page = label_pages.get(kwargs.get("pageToken"))
                if page is None:
                    page = {"messages": []}
                return _Request(page)
        query_pages = self.pages_by_query.get(query) if query else None
        if query_pages is not None:
            page = query_pages.get(kwargs.get("pageToken"))
        else:
            page = self.pages.get(kwargs.get("pageToken"))
        if page is None:
            page = {"messages": []}
        return _Request(page)

    def get(self, **kwargs: Any) -> _Request:
        message_id = kwargs["id"]
        self.get_calls.append(message_id)
        error = self.get_errors.get(message_id)
        if error is not None:
            return _Request(None, error=error)
        once = self.get_fail_once.pop(message_id, None)
        if once is not None:
            return _Request(None, error=once)
        if kwargs.get("format") == "raw":
            return _Request({"id": message_id, "raw": self.raw_messages[message_id]})
        return _Request(self.messages[message_id])

    def batchModify(self, **kwargs: Any) -> _Request:
        self.batch_modify_calls.append(kwargs)
        body = kwargs.get("body") or {}
        first_id = (body.get("ids") or [None])[0]
        error = self.batch_modify_errors.get(first_id)
        if error is not None:
            return _Request(None, error=error)
        return _Request({})


class FakeLabels:
    def __init__(
        self,
        labels: list[dict[str, str]] | None = None,
        details: dict[str, dict[str, Any] | Exception] | None = None,
        call_errors: dict[str, Exception] | None = None,
    ) -> None:
        self.labels = labels or []
        self.details = details or {}
        # Failures to raise from one call, keyed "delete:<id>",
        # "patch:<id>" or "create:<name>".
        self.call_errors = call_errors or {}
        self.created: list[dict[str, Any]] = []
        self.get_calls: list[str] = []
        self.deleted: list[str] = []
        self.patched: list[dict[str, Any]] = []

    def list(self, **kwargs: Any) -> _Request:
        # Strict like the real client: googleapiclient validates kwargs
        # against the discovery doc, and labels.list takes only userId
        # (no pageToken, no pagination). A caller passing pageToken
        # must fail here, the way it fails live, not silently pass.
        unexpected = sorted(set(kwargs) - {"userId"})
        if unexpected:
            raise TypeError(
                "Got an unexpected keyword argument " + ", ".join(unexpected)
            )
        return _Request({"labels": self.labels})

    def get(self, **kwargs: Any) -> _Request:
        label_id = kwargs["id"]
        self.get_calls.append(label_id)
        detail = self.details.get(label_id)
        if isinstance(detail, Exception):
            return _Request(None, error=detail)
        if detail is not None:
            return _Request(detail)
        return _Request({"id": label_id, "name": label_id})

    def create(self, **kwargs: Any) -> _Request:
        body = kwargs["body"]
        error = self.call_errors.get(f"create:{body['name']}")
        if error is not None:
            return _Request(None, error=error)
        created = {"id": "label-new", "name": body["name"]}
        self.created.append(body)
        self.labels.append(created)
        return _Request(created)

    def delete(self, **kwargs: Any) -> _Request:
        label_id = kwargs["id"]
        error = self.call_errors.get(f"delete:{label_id}")
        if error is not None:
            return _Request(None, error=error)
        self.deleted.append(label_id)
        self.labels = [item for item in self.labels if item.get("id") != label_id]
        return _Request({})

    def patch(self, **kwargs: Any) -> _Request:
        label_id = kwargs["id"]
        body = kwargs["body"]
        error = self.call_errors.get(f"patch:{label_id}")
        if error is not None:
            return _Request(None, error=error)
        self.patched.append({"id": label_id, "name": body["name"]})
        for item in self.labels:
            if item.get("id") == label_id:
                item["name"] = body["name"]
        return _Request({"id": label_id, "name": body["name"]})


class FakeFilters:
    """Records filters list/create/get/delete calls.

    ``list_responses`` scripts successive ``list`` calls: each call
    returns the next list in turn (the last repeats), modelling the
    live ``filters.list`` returning a partial, growing superset.
    Without it, every list returns ``filters``. ``call_errors``
    maps ``"delete:<id>"``, ``"create:<from>"`` or ``"get:<id>"``
    to the exception that call raises. ``ops`` records every
    create/delete in call order, so a test can assert
    delete-then-create sequencing. ``created``/``deleted`` are the
    bodies/ids in creation/deletion order; creates and deletes
    mutate ``filters`` the way the live account changes, so a later
    list or get sees them.
    """

    def __init__(
        self,
        filters: list[dict[str, Any]] | None = None,
        list_responses: list[list[dict[str, Any]]] | None = None,
        call_errors: dict[str, Exception] | None = None,
    ) -> None:
        self.filters = filters or []
        self.list_responses = list_responses
        self.call_errors = call_errors or {}
        self._list_calls = 0
        self.list_calls: list[dict[str, Any]] = []
        self.get_calls: list[str] = []
        self.created: list[dict[str, Any]] = []
        self.deleted: list[str] = []
        self.ops: list[tuple[str, Any]] = []

    def list(self, **kwargs: Any) -> _Request:
        self.list_calls.append(kwargs)
        if self.list_responses is not None:
            index = min(self._list_calls, len(self.list_responses) - 1)
            self._list_calls += 1
            return _Request({"filter": self.list_responses[index]})
        return _Request({"filter": self.filters})

    def get(self, **kwargs: Any) -> _Request:
        filter_id = kwargs["id"]
        self.get_calls.append(filter_id)
        error = self.call_errors.get(f"get:{filter_id}")
        if error is not None:
            return _Request(None, error=error)
        for entry in self.filters:
            if entry.get("id") == filter_id:
                return _Request(dict(entry))
        return _Request(
            None,
            error=HttpError(
                SimpleNamespace(status=404, reason="Not Found"),
                b'{"error": {"errors": [{"reason": "notFound"}], "code": 404}}',
            ),
        )

    def create(self, **kwargs: Any) -> _Request:
        body = kwargs["body"]
        from_value = (body.get("criteria") or {}).get("from", "")
        error = self.call_errors.get(f"create:{from_value}")
        if error is not None:
            return _Request(None, error=error)
        created = {"id": f"filter-new-{len(self.created) + 1}", **body}
        self.created.append(body)
        self.ops.append(("create", body))
        self.filters.append(created)
        return _Request(dict(created))

    def delete(self, **kwargs: Any) -> _Request:
        filter_id = kwargs["id"]
        error = self.call_errors.get(f"delete:{filter_id}")
        if error is not None:
            return _Request(None, error=error)
        self.deleted.append(filter_id)
        self.ops.append(("delete", filter_id))
        self.filters = [entry for entry in self.filters if entry.get("id") != filter_id]
        return _Request({})


class FakeSettings:
    def __init__(
        self,
        filters: list[dict[str, Any]] | None = None,
        filter_list_responses: list[list[dict[str, Any]]] | None = None,
        filter_call_errors: dict[str, Exception] | None = None,
    ) -> None:
        self._filters = FakeFilters(filters, filter_list_responses, filter_call_errors)

    def filters(self) -> FakeFilters:
        return self._filters


class FakeUsers:
    def __init__(
        self,
        messages: FakeMessages,
        labels: FakeLabels,
        settings: FakeSettings | None = None,
    ) -> None:
        self._messages = messages
        self._labels = labels
        self._settings = settings or FakeSettings()

    def messages(self) -> FakeMessages:
        return self._messages

    def labels(self) -> FakeLabels:
        return self._labels

    def settings(self) -> FakeSettings:
        return self._settings


class FakeCalendarList:
    def __init__(self, calendars: list[dict[str, Any]] | None = None) -> None:
        self.calendars = calendars or []
        self.list_calls: list[dict[str, Any]] = []

    def list(self, **kwargs: Any) -> _Request:
        self.list_calls.append(kwargs)
        return _Request({"items": self.calendars})


class FakeEvents:
    """Records events().list calls; pages are keyed by pageToken."""

    def __init__(self, pages: dict[str | None, dict[str, Any]] | None = None) -> None:
        self.pages = pages or {None: {"items": []}}
        self.list_calls: list[dict[str, Any]] = []

    def list(self, **kwargs: Any) -> _Request:
        self.list_calls.append(kwargs)
        page = self.pages.get(kwargs.get("pageToken"))
        if page is None:
            page = {"items": []}
        items = list(page.get("items", []) or [])
        if kwargs.get("maxResults") is not None:
            items = items[: kwargs["maxResults"]]
        result = {"items": items}
        if page.get("nextPageToken"):
            result["nextPageToken"] = page["nextPageToken"]
        return _Request(result)


class FakeCalendarService:
    def __init__(
        self,
        calendars: list[dict[str, Any]] | None = None,
        event_pages: dict[str | None, dict[str, Any]] | None = None,
    ) -> None:
        self.calendar_list_api = FakeCalendarList(calendars)
        self.events_api = FakeEvents(event_pages)

    def calendarList(self) -> FakeCalendarList:
        return self.calendar_list_api

    def events(self) -> FakeEvents:
        return self.events_api


class FakeBatch:
    """Mimics googleapiclient's BatchHttpRequest for the test fakes."""

    def __init__(self) -> None:
        self._items: list[tuple[Any, Any, str | None]] = []

    def add(
        self, request: Any, callback: Any = None, request_id: str | None = None
    ) -> None:
        self._items.append((request, callback, request_id))

    def execute(self) -> None:
        for request, callback, request_id in self._items:
            try:
                response: Any = request.execute()
                exception: Exception | None = None
            except Exception as exc:  # noqa: BLE001 - delivered to the callback
                response = None
                exception = exc
            if callback is not None:
                callback(request_id, response, exception)


class FakeService:
    def __init__(
        self,
        pages: dict[str | None, dict[str, Any]] | None = None,
        messages: dict[str, dict[str, Any]] | None = None,
        labels: list[dict[str, str]] | None = None,
        label_details: dict[str, dict[str, Any] | Exception] | None = None,
        raw_messages: dict[str, str] | None = None,
        filters: list[dict[str, Any]] | None = None,
        filter_list_responses: list[list[dict[str, Any]]] | None = None,
        filter_call_errors: dict[str, Exception] | None = None,
        label_call_errors: dict[str, Exception] | None = None,
        pages_by_query: (dict[str, dict[str | None, dict[str, Any]]] | None) = None,
        pages_by_label_ids: (
            dict[tuple[str, ...], dict[str | None, dict[str, Any]]] | None
        ) = None,
        list_errors: dict[str, Exception] | None = None,
        batch_modify_errors: dict[str, Exception] | None = None,
        get_errors: dict[str, Exception] | None = None,
        get_fail_once: dict[str, Exception] | None = None,
        list_fail_once: dict[str, Exception] | None = None,
    ) -> None:
        self.messages_api = FakeMessages(
            pages,
            messages,
            raw_messages,
            pages_by_query,
            pages_by_label_ids,
            list_errors,
            batch_modify_errors,
            get_errors,
            get_fail_once,
            list_fail_once,
        )
        self.labels_api = FakeLabels(labels, label_details, label_call_errors)
        self.settings_api = FakeSettings(
            filters, filter_list_responses, filter_call_errors
        )

    def users(self) -> FakeUsers:
        return FakeUsers(self.messages_api, self.labels_api, self.settings_api)

    def new_batch_http_request(self, callback: Any = None) -> FakeBatch:
        return FakeBatch()


@pytest.fixture
def payload() -> dict[str, Any]:
    return make_payload()


@pytest.fixture
def fake_service(payload: dict[str, Any]) -> FakeService:
    return FakeService(
        pages={None: {"messages": [{"id": "msg-1"}]}},
        messages={"msg-1": payload},
    )


@pytest.fixture
def fake_calendar_service() -> FakeCalendarService:
    return FakeCalendarService(
        calendars=[
            {"id": "primary", "summary": "Fictional Calendar"},
            {"id": "team@example.com", "summary": "Team Calendar"},
        ],
        event_pages={
            None: {
                "items": [
                    {
                        "summary": "Fictional Standup",
                        "start": {"dateTime": "2026-10-28T09:00:00-04:00"},
                        "end": {"dateTime": "2026-10-28T09:30:00-04:00"},
                        "description": "Daily sync",
                        "location": "Room 1",
                        "status": "confirmed",
                        "creator": {"email": "organizer@example.com"},
                        "organizer": {"email": "organizer@example.com"},
                        "attendees": [{"email": "attendee@example.com"}],
                    },
                    {
                        "summary": "All-day Fictional Holiday",
                        "start": {"date": "2026-10-29"},
                        "end": {"date": "2026-10-30"},
                    },
                ],
                "nextPageToken": "p2",
            },
            "p2": {"items": []},
        },
    )
