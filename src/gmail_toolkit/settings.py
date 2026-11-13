"""Runtime settings for the toolkit.

One dataclass holds the numbers that used to be scattered magic constants
(page sizes, batch chunk sizes, retry budgets). Library and embedding
callers can pass a ``Settings`` instance to the API wrappers; the CLI uses
the defaults, so no new flags are needed to get the current behaviour.
Adding a user-facing setting later means adding a field here and a CLI
option that builds one, not hunting constants across modules.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    """Tunable behaviour for the Gmail/Calendar wrappers."""

    gmail_page_size: int = 500
    calendar_page_size: int = 250
    batch_modify_chunk_size: int = 1000
    # Batch fetches run 25 messages at a time, so no single batch
    # call is a 500-unit burst: the archive check's recent slice
    # arrives in small chunks the quota pacer can space, instead of
    # draining the minute's allowance in seconds (observed live
    # 2026-11-12: a 207-message slice refused 23 of its first 100
    # sub-requests at once).
    batch_request_size: int = 25
    max_attempts: int = 3
    retry_base_delay_seconds: float = 1.0
    # Quota pacing: the per-minute budget this process holds itself
    # to, in Gmail API units. Google documents a 6,000 units/min
    # per-user limit, but live full runs tripped at ~3,000/min, so
    # the effective limit for this account is lower; 2,400 sits
    # below the observed trip point with margin, leaving headroom
    # for the account's other clients too. The pacer is a token
    # bucket refilled at this rate and capped at a 250-unit burst,
    # so the spend is steady instead of the whole budget going out
    # in seconds (a rolling 60-second cap alone let 2,375 units out
    # in ~7s and the server refused most of a 1,000-message fetch,
    # live 2026-11-13). Set GMAIL_QUOTA_UNITS_PER_MINUTE to override.
    quota_units_per_minute: int = 2400
    # Per-request socket timeout for the Google API transport. The
    # googleapiclient default is 60s; the filters list for a large
    # account takes ~65s to answer (and then 503s), so 60s fires
    # before the response arrives and the failure looks like a network
    # timeout instead of the server's real answer.
    http_timeout_seconds: float = 120.0


DEFAULT_SETTINGS = Settings()
