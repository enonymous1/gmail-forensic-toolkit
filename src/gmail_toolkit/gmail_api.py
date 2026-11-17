"""Thin, paginated, retrying wrappers over the Gmail API.

The original commands called ``messages().list()`` once and processed only
the first page, and made one ``get`` / ``modify`` call per message with no
retry. These helpers page through ``nextPageToken``, retry transient
(429 / 5xx) failures with backoff, and use ``batchModify`` for labelling so
organising a sender is one call per 1,000 messages instead of one per message.

Only the shapes the Gmail API actually returns are assumed here: ``list``
responses carry ``messages`` and optionally ``nextPageToken``; a message
carries ``id``. Anything else is treated as absent, never as an error.
"""

from __future__ import annotations

import base64
import http.client
import json
import logging
import random
import time
from collections.abc import Callable, Iterable
from functools import partial
from typing import Any, TypeVar

from googleapiclient.errors import HttpError

from .services import GmailService
from .settings import DEFAULT_SETTINGS, Settings

logger = logging.getLogger(__name__)

RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})

# Reasons a 403 carries when it means "slow down" rather than
# "no permission". Google returns quota exhaustion as HTTP 403, not
# 429, so it must be detected from the error body, not the status.
_RATE_LIMIT_REASONS = frozenset({"rateLimitExceeded", "userRateLimitExceeded"})

# Wait before retrying a quota refusal. A quota error means the
# minute's allowance is spent, and the doubling backoff (1s, 2s)
# retries inside the same spent minute and fails again — observed
# live 2026-11-12, three attempts in 5s, all refused. A full minute
# guarantees a fresh window under both fixed-window and rolling
# enforcement.
_QUOTA_RETRY_DELAY_SECONDS = 60.0

# Quota cost of one call, by operation name (Google's published
# costs: list/get 5, label writes 5, batchModify 50, filters list
# 1). A batch call costs 5 per sub-request, so its cost is passed
# explicitly instead of looked up here. Unknown operations cost 0:
# they are not Gmail calls (or their cost is unknown) and are
# neither counted nor paced.
_QUOTA_COSTS = {
    "messages.list": 5,
    "messages.get": 5,
    "messages.getMetadata": 5,
    "messages.batchGet": 5,
    "messages.batchModify": 50,
    "labels.list": 1,
    "labels.get": 1,
    "labels.create": 5,
    "labels.delete": 5,
    "labels.patch": 5,
    "settings.filters.list": 1,
    "settings.filters.create": 5,
    "settings.filters.delete": 5,
    "settings.filters.get": 5,
}


class QuotaLimiter:
    """Paces Gmail API calls so one process stays under a unit budget.

    A token bucket refilled at ``units_per_minute`` per minute,
    capped at ``burst`` units (never more than one minute's budget).
    :meth:`acquire` waits for enough tokens before a call goes out,
    so the spend is steady at the budget rate instead of the whole
    budget going out in a burst. The rolling 60-second window this
    replaces let 2,375 units out in ~7s, and the server refused 634
    of 1,000 batched fetches even though the rolling total stayed
    under budget (observed live 2026-11-13) — the burst, not the
    minute's total, is what trips it. It can only see this process's
    calls — the account's other clients (phone, web UI) share the
    same bucket, which is why the budget sits below Google's limit
    rather than at it. The server refusal plus the retryer stay as
    the backstop for anything outside this process.
    """

    def __init__(
        self,
        units_per_minute: int,
        *,
        burst: int = 250,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.units_per_minute = units_per_minute
        self.burst = min(burst, units_per_minute) if units_per_minute > 0 else burst
        self._clock = clock
        self._sleep = sleep
        self._tokens = float(self.burst)
        self._last = clock()

    def acquire(self, cost: int) -> None:
        """Wait until *cost* units are available, then book them."""
        if cost <= 0 or self.units_per_minute <= 0:
            return
        if cost > self.units_per_minute:
            # A single call bigger than the whole budget cannot be
            # paced below it — send it rather than wait forever.
            logger.warning(
                "Quota cost %d exceeds the %d/min budget; sending anyway",
                cost,
                self.units_per_minute,
            )
            self._tokens = 0.0
            self._last = self._clock()
            return
        rate = self.units_per_minute / 60.0
        while True:
            now = self._clock()
            self._tokens = min(
                float(self.burst),
                self._tokens + (now - self._last) * rate,
            )
            self._last = now
            if self._tokens >= cost:
                self._tokens -= cost
                return
            wait = (cost - self._tokens) / rate
            logger.info(
                "Quota pacing: waiting %.1fs for %d unit(s) (%d token(s) available)",
                wait,
                cost,
                int(self._tokens),
            )
            self._sleep(wait)


# The limiter for this process, installed once by the CLI. None
# means no pacing (library callers and tests opt in explicitly).
_QUOTA_LIMITER: QuotaLimiter | None = None


def set_quota_limiter(limiter: QuotaLimiter | None) -> None:
    """Install (or clear) the process-wide quota limiter."""
    global _QUOTA_LIMITER
    _QUOTA_LIMITER = limiter


def _rate_limit_error(exc: HttpError) -> bool:
    """Whether *exc* is a 403 quota error (retryable) rather than a denial.

    Google returns quota exhaustion as HTTP 403 with reason
    ``rateLimitExceeded`` (or ``userRateLimitExceeded``) — not 429 —
    so it must be detected from the error body, not the status. The
    Gmail body carries the reason in ``error.errors`` (the classic
    Google format); other Google bodies use ``error.details``. The
    client library already parses whichever key is present into
    ``exc.error_details``, so read that first and fall back to the
    raw content.
    """
    if getattr(getattr(exc, "resp", None), "status", None) != 403:
        return False
    items: list[Any] = []
    details = getattr(exc, "error_details", None)
    if isinstance(details, list):
        items = details
    elif isinstance(details, dict):
        items = [details]
    if not items:
        try:
            payload = json.loads(exc.content or b"{}")
        except (ValueError, TypeError):
            return False
        error = payload.get("error", {}) if isinstance(payload, dict) else {}
        for key in ("detail", "details", "errors"):
            value = error.get(key)
            if isinstance(value, list):
                items.extend(value)
            elif isinstance(value, dict):
                items.append(value)
    return any(
        isinstance(item, dict) and item.get("reason") in _RATE_LIMIT_REASONS
        for item in items
    )


# A failed request that never reached the server (or never got an
# answer back) is transient too: a socket timeout, a dropped
# connection, a TLS error, a DNS failure, a malformed HTTP response.
# These are retried the same way as a 5xx, since the next attempt
# usually succeeds.
_TRANSIENT_NETWORK_ERRORS = (OSError, http.client.HTTPException)

# Everything execute_with_retry catches: a retryable HttpError, or a
# network failure. A single tuple so the bare `raise` below stays
# inside the except block that caught it.
_RETRYABLE_EXCEPTIONS = (HttpError, *_TRANSIENT_NETWORK_ERRORS)
_DEFAULT_PAGE_SIZE = DEFAULT_SETTINGS.gmail_page_size

T = TypeVar("T")


def _retryable_error(exc: Exception) -> bool:
    """Whether *exc* is worth retrying (same rule as execute_with_retry)."""
    if isinstance(exc, HttpError):
        status = getattr(getattr(exc, "resp", None), "status", None)
        return status in RETRYABLE_STATUSES or _rate_limit_error(exc)
    return isinstance(exc, _TRANSIENT_NETWORK_ERRORS)


def _backoff_delay(attempt: int, base_delay_seconds: float) -> float:
    """Delay before retry attempt *attempt* (doubles, plus up to 25% jitter)."""
    delay = base_delay_seconds * (2 ** (attempt - 1))
    return delay + random.uniform(0, delay * 0.25)


def execute_with_retry(
    execute: Callable[[], T],
    max_attempts: int = 3,
    base_delay_seconds: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
    settings: Settings | None = None,
    operation: str = "",
    quota_cost: int | None = None,
    limiter: QuotaLimiter | None = None,
) -> T:
    """Execute *execute*, retrying transient Gmail failures with backoff.

    The delay doubles each attempt, plus a small random jitter (up to 25%
    of the delay). Without jitter, every client that hit the same quota
    wall retries in lockstep and hits it again together; the jitter
    spreads retries out. When *settings* is given it supplies the attempt
    budget and base delay, overriding the explicit arguments.

    Retried: an HttpError with a retryable status (429 / 5xx), and a
    network failure that never produced a response (socket timeout,
    dropped connection, TLS or DNS error, malformed HTTP response).
    A non-retryable HttpError (a 4xx other than 429) is raised at once.

    When *operation* names the Gmail method (for example
    ``"settings.filters.list"``), each call is logged: success at
    DEBUG with the elapsed time, and the final failure at WARNING
    with the attempt count and elapsed time. The log carries the
    operation and the timing only — never request or response
    bodies — so it is safe to keep as a review record. Pass
    ``--log-file`` to write it to a file.

    Quota pacing: before every attempt (including retries, which are
    billable calls too) the process-wide limiter — or *limiter* when
    given — books the call's cost, waiting first if the last minute
    is already spent. The cost comes from *quota_cost* when given,
    else the per-operation table; unknown operations cost 0.
    """
    if settings is not None:
        max_attempts = settings.max_attempts
        base_delay_seconds = settings.retry_base_delay_seconds
    effective_limiter = limiter if limiter is not None else _QUOTA_LIMITER
    cost = quota_cost if quota_cost is not None else _QUOTA_COSTS.get(operation, 0)
    attempt = 0
    started = time.monotonic()
    while True:
        attempt += 1
        if effective_limiter is not None:
            effective_limiter.acquire(cost)
        try:
            result = execute()
        except _RETRYABLE_EXCEPTIONS as exc:
            if isinstance(exc, HttpError):
                status = getattr(exc, "resp", None)
                status_code = getattr(status, "status", None)
                retryable = status_code in RETRYABLE_STATUSES or _rate_limit_error(exc)
                label = f"Gmail error {status_code}"
            else:
                retryable = True
                label = f"network error {type(exc).__name__}"
            if retryable and attempt < max_attempts:
                if isinstance(exc, HttpError) and _rate_limit_error(exc):
                    delay = _QUOTA_RETRY_DELAY_SECONDS
                else:
                    delay = _backoff_delay(attempt, base_delay_seconds)
                logger.warning(
                    "Transient %s; retrying in %.2fs (attempt %s/%s)",
                    label,
                    delay,
                    attempt,
                    max_attempts,
                )
                sleep(delay)
                continue
            if operation:
                logger.warning(
                    "API call %s failed after %s attempt(s) in %.2fs: %s",
                    operation,
                    attempt,
                    time.monotonic() - started,
                    exc,
                )
            raise
        if operation:
            logger.debug(
                "API call %s succeeded in %.2fs",
                operation,
                time.monotonic() - started,
            )
        return result


def _list_messages(
    service: GmailService,
    query: str | None,
    request_size: int,
    page_token: str | None,
    label_ids: list[str] | None = None,
) -> Any:
    kwargs: dict[str, Any] = {
        "userId": "me",
        "q": query,
        "maxResults": request_size,
        "pageToken": page_token,
    }
    if label_ids is not None:
        # Exact, unlike a `label:<name>` search query: label names
        # carry spaces, slashes, tildes and apostrophes, and the
        # search parser splits on them. Only set when asked, so a
        # plain query list sends exactly the parameters it always did.
        kwargs["labelIds"] = label_ids
    return service.users().messages().list(**kwargs).execute()


def iter_pages(
    fetch_page: Callable[[int, str | None], Any],
    items_key: str,
    max_results: int | None = None,
    page_size: int = _DEFAULT_PAGE_SIZE,
    settings: Settings | None = None,
    operation: str = "",
) -> Iterable[list[Any]]:
    """Yield one page of items at a time, following ``nextPageToken``.

    A page token that repeats means the server is not advancing, so it
    ends the iteration instead of looping forever. A page larger than the
    remaining budget is truncated, so callers never get more than
    *max_results* items even if the server ignores the requested size.
    """
    seen_tokens: set[str | None] = set()
    page_token: str | None = None
    yielded = 0
    while True:
        if page_token in seen_tokens:
            break
        seen_tokens.add(page_token)
        remaining = None if max_results is None else max_results - yielded
        if remaining is not None and remaining <= 0:
            break
        request_size = page_size if remaining is None else min(page_size, remaining)
        response = execute_with_retry(
            partial(fetch_page, request_size, page_token),
            settings=settings,
            operation=operation,
        )
        items = response.get(items_key, []) or []
        if remaining is not None:
            items = items[:remaining]
        yield items
        yielded += len(items)
        page_token = response.get("nextPageToken")
        if not page_token:
            break


def list_message_ids(
    service: GmailService,
    query: str | None = None,
    max_results: int | None = None,
    page_size: int | None = None,
    settings: Settings | None = None,
    label_ids: list[str] | None = None,
) -> list[str]:
    """Return message IDs for *query*, following every page of results.

    With *label_ids* set, only messages carrying one of those labels
    are returned (the API's exact label filter — a ``label:<name>``
    search query cannot express names with spaces or punctuation).
    """
    if max_results is not None and max_results <= 0:
        return []
    effective_page_size = (
        page_size
        if page_size is not None
        else (settings or DEFAULT_SETTINGS).gmail_page_size
    )
    message_ids: list[str] = []
    for page in iter_pages(
        partial(_list_messages, service, query, label_ids=label_ids),
        "messages",
        max_results=max_results,
        page_size=effective_page_size,
        settings=settings,
        operation="messages.list",
    ):
        for message in page:
            message_id = message.get("id")
            if message_id:
                message_ids.append(message_id)
    return message_ids


def _message_request(
    service: GmailService, message_id: str, message_format: str
) -> Any:
    return (
        service.users()
        .messages()
        .get(userId="me", id=message_id, format=message_format)
    )


def _get_message(service: GmailService, message_id: str, message_format: str) -> Any:
    return _message_request(service, message_id, message_format).execute()


def get_message(
    service: GmailService,
    message_id: str,
    message_format: str = "full",
    settings: Settings | None = None,
) -> Any:
    """Fetch one message, retrying transient failures."""
    return execute_with_retry(
        partial(_get_message, service, message_id, message_format),
        settings=settings,
        operation="messages.get",
    )


def _metadata_request(
    service: GmailService, message_id: str, headers: list[str]
) -> Any:
    return (
        service.users()
        .messages()
        .get(
            userId="me",
            id=message_id,
            format="metadata",
            metadataHeaders=headers,
        )
    )


def _get_metadata(service: GmailService, message_id: str, headers: list[str]) -> Any:
    return _metadata_request(service, message_id, headers).execute()


def get_message_metadata(
    service: GmailService,
    message_id: str,
    metadata_headers: Iterable[str],
    settings: Settings | None = None,
) -> Any:
    """Fetch one message's metadata headers, retrying transient failures."""
    headers = list(metadata_headers)
    return execute_with_retry(
        partial(_get_metadata, service, message_id, headers),
        settings=settings,
        operation="messages.getMetadata",
    )


def _batch_execute(
    service: GmailService, requests: list[Any], settings: Settings | None = None
) -> list[tuple[Any, Exception | None]]:
    """Run *requests* through the service's batch support, in order.

    Returns ``(response, exception)`` pairs in request order, so callers
    decide per request whether an error aborts or is skipped. The batch
    call itself is retried on transient failures; a per-request failure
    inside an otherwise successful batch is *not* individually retried —
    the caller sees it as that request's exception. Services without
    batch support (older test fakes) fall back to sequential executes,
    each retried the usual way.
    """
    builder = getattr(service, "new_batch_http_request", None)
    if builder is None:
        results: list[tuple[Any, Exception | None]] = []
        for request in requests:
            try:
                results.append(
                    (
                        execute_with_retry(
                            request.execute,
                            settings=settings,
                            operation="messages.get",
                        ),
                        None,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - reported per request
                results.append((None, exc))
        return results

    collected: dict[str, tuple[Any, Exception | None]] = {}

    def _callback(request_id: str, response: Any, exception: Exception | None) -> None:
        collected[str(request_id)] = (response, exception)

    batch = builder()
    for index, request in enumerate(requests):
        batch.add(request, callback=_callback, request_id=str(index))
    execute_with_retry(
        batch.execute,
        settings=settings,
        operation="messages.batchGet",
        # One batch call costs 5 units per sub-request it carries.
        quota_cost=5 * len(requests),
    )
    return [
        collected.get(
            str(index), (None, RuntimeError("Batch request produced no result"))
        )
        for index in range(len(requests))
    ]


def _batch_fetch_in_order(
    service: GmailService,
    ids: list[str],
    make_request: Callable[[str], Any],
    settings: Settings | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> list[Any]:
    """Fetch *ids* via batch requests, retrying the failed ones.

    Each attempt builds fresh requests for the ids that still need
    fetching — a request object cannot be re-executed for a real
    retry — and runs them through ``_chunked_batch``. A per-request
    failure with a retryable status (429 / 5xx) is retried, only the
    failed ids, as a smaller batch, which is what the per-user
    concurrent-request limit cares about. A non-retryable failure
    aborts with that error at once. Returns responses in *ids* order.
    """
    effective = settings or DEFAULT_SETTINGS
    max_attempts = effective.max_attempts
    base_delay = effective.retry_base_delay_seconds
    results: dict[str, Any] = {}
    pending = list(ids)
    attempt = 0
    while pending:
        attempt += 1
        pairs = _chunked_batch(
            service, [make_request(mid) for mid in pending], settings
        )
        first_fatal: tuple[str, Exception] | None = None
        still_pending: list[str] = []
        quota_hit = False
        for mid, (_response, exc) in zip(pending, pairs, strict=True):
            if exc is None:
                results[mid] = _response
            elif _retryable_error(exc) and attempt < max_attempts:
                still_pending.append(mid)
                if isinstance(exc, HttpError) and _rate_limit_error(exc):
                    quota_hit = True
            elif first_fatal is None:
                first_fatal = (mid, exc)
        if first_fatal is not None:
            mid, exc = first_fatal
            # The id and the error body are the diagnosis: without them
            # a skipped archive check cannot say which message refused
            # or why (observed live 2026-11-12: a per-request HTTP 403
            # with neither in the log).
            logger.warning("Batch fetch failed for message %r: %s", mid, exc)
            raise exc
        pending = still_pending
        if pending:
            delay = (
                _QUOTA_RETRY_DELAY_SECONDS
                if quota_hit
                else _backoff_delay(attempt, base_delay)
            )
            logger.warning(
                "Transient batch error; retrying %d request(s) in %.2fs "
                "(attempt %s/%s)",
                len(pending),
                delay,
                attempt,
                max_attempts,
            )
            sleep(delay)
    return [results[mid] for mid in ids]


def _chunked_batch(
    service: GmailService,
    requests: list[Any],
    settings: Settings | None = None,
) -> list[tuple[Any, Exception | None]]:
    """Run *requests* in batches of ``Settings.batch_request_size``."""
    chunk_size = (settings or DEFAULT_SETTINGS).batch_request_size
    results: list[tuple[Any, Exception | None]] = []
    for start in range(0, len(requests), chunk_size):
        results.extend(
            _batch_execute(service, requests[start : start + chunk_size], settings)
        )
    return results


def decode_raw_message(raw: str) -> bytes:
    """Decode a Gmail API ``format=raw`` payload (base64url, unpadded).

    The API omits padding, so it is restored before decoding; a payload
    that is not valid base64url raises, as an API anomaly should abort
    the archive rather than write a corrupt ``.eml``.
    """
    padded = raw + "=" * (-len(raw) % 4)
    return base64.urlsafe_b64decode(padded)


def batch_get_messages(
    service: GmailService,
    message_ids: Iterable[str],
    message_format: str = "full",
    settings: Settings | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> list[Any]:
    """Fetch many messages with batch requests, in the given order.

    This replaces one HTTP call per message (the old N+1 pattern in
    scrape, digest, and archive) with one batch call per
    ``Settings.batch_request_size`` messages. A per-request error
    with a retryable status (429 / 5xx) is retried first — only the
    failed requests, as a smaller batch — and the first error that
    remains after the retries aborts, matching what sequential
    ``get_message`` calls did.
    """
    ids = list(message_ids)
    return _batch_fetch_in_order(
        service,
        ids,
        lambda mid: _message_request(service, mid, message_format),
        settings,
        sleep,
    )


def batch_get_message_metadata(
    service: GmailService,
    message_ids: Iterable[str],
    metadata_headers: Iterable[str],
    settings: Settings | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> list[Any]:
    """Fetch many messages' metadata headers with batch requests, in order."""
    headers = list(metadata_headers)
    ids = list(message_ids)
    return _batch_fetch_in_order(
        service,
        ids,
        lambda mid: _metadata_request(service, mid, headers),
        settings,
        sleep,
    )


def list_labels(
    service: GmailService, settings: Settings | None = None
) -> list[dict[str, Any]]:
    """Return every label, retrying transient failures.

    The response carries a single ``labels`` array (no pagination:
    ``labels.list`` takes no ``pageToken`` and the response carries
    no ``nextPageToken``). The list response carries only each
    label's ``id`` and ``name``; use :func:`get_label` for the full
    detail (counts, visibility, colour).
    """
    response = execute_with_retry(
        partial(_list_labels, service),
        settings=settings,
        operation="labels.list",
    )
    labels = response.get("labels", []) if isinstance(response, dict) else []
    return [entry for entry in labels if isinstance(entry, dict)]


def _list_labels(service: GmailService) -> Any:
    return service.users().labels().list(userId="me").execute()


def _fetch_label(service: GmailService, label_id: str) -> Any:
    return service.users().labels().get(userId="me", id=label_id).execute()


def _list_filters(service: GmailService) -> Any:
    return service.users().settings().filters().list(userId="me").execute()


def list_filters(
    service: GmailService, settings: Settings | None = None
) -> list[dict[str, Any]]:
    """Return every filter (criteria + action), retrying transient failures.

    The response carries a single ``filter`` array (no pagination).
    Each entry has an ``id``, a ``criteria`` object (from, to,
    subject, query, hasAttachment, size, ...) and an ``action``
    object (addLabelIds, removeLabelIds, forwardTo, ...).
    """
    response = execute_with_retry(
        partial(_list_filters, service),
        settings=settings,
        operation="settings.filters.list",
    )
    filters = response.get("filter", []) if isinstance(response, dict) else []
    return [entry for entry in filters if isinstance(entry, dict)]


def list_filters_stabilized(
    service: GmailService,
    settings: Settings | None = None,
    *,
    max_calls: int = 10,
    stable_rounds: int = 3,
) -> tuple[list[dict[str, Any]], int, bool]:
    """List filters until the returned ID set stops growing.

    ``filters.list`` returns a partial, growing superset (observed
    live: 346 -> 360 -> 375 across calls, never the full 999), so a
    single call is not the account's filter list. This loops until
    the same ID set comes back ``stable_rounds`` times in a row, or
    ``max_calls`` calls have been made. Returns ``(filters, calls,
    stabilized)``; ``filters`` is the union of everything seen (one
    entry per ID, first-seen wins), so even an unstabilized run
    plans from the best coverage available. Callers must report
    the seen count and whether the list stabilized.
    """
    seen: dict[str, dict[str, Any]] = {}
    calls = 0
    run = 0
    previous_ids: frozenset[str] | None = None
    while calls < max_calls:
        current = list_filters(service, settings)
        calls += 1
        for entry in current:
            filter_id = entry.get("id")
            if filter_id:
                seen.setdefault(str(filter_id), entry)
        # The comparison is on the set this call returned, not the
        # cumulative union: a server flapping between subsets must
        # not read as stable just because the union stopped growing.
        ids = frozenset(str(entry["id"]) for entry in current if entry.get("id"))
        if ids == previous_ids:
            run += 1
        else:
            run = 1
        previous_ids = ids
        if run >= stable_rounds:
            break
    return list(seen.values()), calls, run >= stable_rounds


def _create_filter(service: GmailService, body: dict[str, Any]) -> Any:
    return service.users().settings().filters().create(userId="me", body=body).execute()


def create_filter(
    service: GmailService, body: dict[str, Any], settings: Settings | None = None
) -> dict[str, Any]:
    """Create a filter from an API ``Filter`` body; return the created entry.

    The body is ``{"criteria": {...}, "action": {...}}`` with label
    IDs (not names) in ``addLabelIds`` — resolve names first via
    ``list_labels``. The API has no update method: editing a filter
    is delete + create. A created filter applies to new mail only.
    """
    created = execute_with_retry(
        partial(_create_filter, service, body),
        settings=settings,
        operation="settings.filters.create",
    )
    return created if isinstance(created, dict) else {}


def _delete_filter(service: GmailService, filter_id: str) -> Any:
    return (
        service.users().settings().filters().delete(userId="me", id=filter_id).execute()
    )


def delete_filter(
    service: GmailService, filter_id: str, settings: Settings | None = None
) -> None:
    """Delete a filter by its live ID."""
    execute_with_retry(
        partial(_delete_filter, service, filter_id),
        settings=settings,
        operation="settings.filters.delete",
    )


def _get_filter(service: GmailService, filter_id: str) -> Any:
    return service.users().settings().filters().get(userId="me", id=filter_id).execute()


def get_filter(
    service: GmailService, filter_id: str, settings: Settings | None = None
) -> dict[str, Any]:
    """Fetch one filter by its live ID, retrying transient failures."""
    fetched = execute_with_retry(
        partial(_get_filter, service, filter_id),
        settings=settings,
        operation="settings.filters.get",
    )
    return fetched if isinstance(fetched, dict) else {}


def get_label(
    service: GmailService, label_id: str, settings: Settings | None = None
) -> dict[str, Any]:
    """Fetch one label's full detail, retrying transient failures."""
    return execute_with_retry(
        partial(_fetch_label, service, label_id),
        settings=settings,
        operation="labels.get",
    )


def fetch_label_details(
    service: GmailService,
    labels: Iterable[dict[str, Any]],
    settings: Settings | None = None,
) -> list[dict[str, Any]]:
    """Fetch the detail of every label in *labels*, skipping failures.

    A label whose detail request fails even after retries (for example a
    label deleted between the list and the get) is skipped rather than
    aborting the whole inventory: the caller can compare the result length
    with the input length to see how many were skipped. Transport failures
    (``OSError``: dropped connections, DNS errors) are skipped the same
    way as API errors — the old code caught only ``HttpError`` despite
    this skip-tolerant claim, so a network blip aborted the inventory.
    Detail requests go through the batch helper, not one call per label.
    """
    label_ids = [str(label["id"]) for label in labels if label.get("id")]
    requests = [_fetch_label_request(service, label_id) for label_id in label_ids]
    by_id: dict[str, dict[str, Any]] = {}
    failed: list[str] = []
    for label_id, (response, exc) in zip(
        label_ids, _chunked_batch(service, requests, settings), strict=False
    ):
        if exc is None:
            by_id[label_id] = response
        else:
            failed.append(label_id)
    # A per-request failure inside a batch is not itself retried, so a
    # transient error on one label gets a second chance the old way
    # before it is skipped for good.
    for label_id in failed:
        try:
            by_id[label_id] = get_label(service, label_id, settings)
        except (HttpError, OSError):
            continue
    return [by_id[label_id] for label_id in label_ids if label_id in by_id]


def _fetch_label_request(service: GmailService, label_id: str) -> Any:
    return service.users().labels().get(userId="me", id=label_id)


def _create_label(service: GmailService, body: dict[str, Any]) -> Any:
    return service.users().labels().create(userId="me", body=body).execute()


def create_label(
    service: GmailService, name: str, settings: Settings | None = None
) -> str:
    """Create a label (parents implied by ``/`` in *name*) and return its ID."""
    body = {
        "name": name,
        "labelListVisibility": "labelShow",
        "messageListVisibility": "show",
    }
    created = execute_with_retry(
        partial(_create_label, service, body),
        settings=settings,
        operation="labels.create",
    )
    return str(created["id"])


def _normalize_label_name(name: str) -> str:
    """The key Gmail compares label names by: casefolded, separators stripped.

    Gmail treats label names as case-insensitive for uniqueness, and
    it also equates separators: a label live as "Vendetta Online"
    conflicts with a create of "Vendetta-Online" (observed live
    2026-11-12 — the create 409'd, and the casefold-only lookup
    missed it, so the sender was skipped). Keeping Unicode letters
    and digits and stripping everything else matches that rule
    without conflating accented names ("Café" stays distinct from
    "Cafe"). Two names that normalize the same cannot both exist
    live, so the key is unambiguous.
    """
    return "".join(ch for ch in name.casefold() if ch.isalnum())


def get_or_create_label(
    service: GmailService, label_name: str, settings: Settings | None = None
) -> str:
    """Return the ID of *label_name*, creating the label if it is missing."""
    for label in list_labels(service, settings):
        if _normalize_label_name(str(label.get("name", ""))) == _normalize_label_name(
            label_name
        ):
            return str(label["id"])

    return create_label(service, label_name, settings=settings)


def _delete_label(service: GmailService, label_id: str) -> Any:
    return service.users().labels().delete(userId="me", id=label_id).execute()


def delete_label(
    service: GmailService, label_id: str, settings: Settings | None = None
) -> None:
    """Delete a label. Its messages keep the mail; they lose the label."""
    execute_with_retry(
        partial(_delete_label, service, label_id),
        settings=settings,
        operation="labels.delete",
    )


def _patch_label(service: GmailService, label_id: str, body: dict[str, Any]) -> Any:
    return service.users().labels().patch(userId="me", id=label_id, body=body).execute()


def patch_label(
    service: GmailService,
    label_id: str,
    name: str,
    settings: Settings | None = None,
) -> None:
    """Rename a label. Its messages keep the label under the new name."""
    execute_with_retry(
        partial(_patch_label, service, label_id, {"name": name}),
        settings=settings,
        operation="labels.patch",
    )


def _batch_modify(service: GmailService, chunk_body: dict[str, Any]) -> Any:
    return (
        service.users().messages().batchModify(userId="me", body=chunk_body).execute()
    )


def modify_messages(
    service: GmailService,
    message_ids: Iterable[str],
    add_label_ids: Iterable[str] | None = None,
    remove_label_ids: Iterable[str] | None = None,
    chunk_size: int | None = None,
    settings: Settings | None = None,
) -> int:
    """Apply label changes with ``batchModify``; return messages modified."""
    ids = list(message_ids)
    if not ids:
        return 0
    effective_chunk = (
        chunk_size
        if chunk_size is not None
        else (settings or DEFAULT_SETTINGS).batch_modify_chunk_size
    )
    body = {
        "ids": [],
        "addLabelIds": list(add_label_ids or []),
        "removeLabelIds": list(remove_label_ids or []),
    }
    modified = 0
    for start in range(0, len(ids), effective_chunk):
        chunk = ids[start : start + effective_chunk]
        chunk_body = dict(body, ids=chunk)
        execute_with_retry(
            partial(_batch_modify, service, chunk_body),
            settings=settings,
            operation="messages.batchModify",
        )
        modified += len(chunk)
    return modified
