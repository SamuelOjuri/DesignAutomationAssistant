"""Transient-failure classification and the failure history kept on a job's result_json."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import random
from typing import Any, Callable, Mapping, Optional, Sequence

from ..monday_client import TransientMondayAPIError
from .storage_ingest import is_retryable_storage_error

ATTEMPT_FAILURES_KEY = "attemptFailures"
TRANSIENT_RETRY_KEY = "transientRetry"
# Publication progress rewrites result_json; these keys must survive it.
RETAINED_FAILURE_KEYS = (ATTEMPT_FAILURES_KEY, TRANSIENT_RETRY_KEY)
MAX_ATTEMPT_FAILURES = 10
TRANSIENT_RETRY_BASE_SECONDS = 60
TRANSIENT_RETRY_MAX_SECONDS = 900


def is_transient_external_failure(exc: BaseException) -> bool:
    """Supabase Storage or Monday unavailability that an unchanged retry can outlast."""
    return isinstance(exc, TransientMondayAPIError) or is_retryable_storage_error(exc)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def transient_retry_allowed(
    record: Optional[Mapping[str, Any]],
    *,
    now: datetime,
    window_seconds: int,
) -> bool:
    if window_seconds <= 0:
        return False
    if record is None:
        return True
    try:
        first_at = datetime.fromisoformat(record["firstAt"])
    except (KeyError, TypeError, ValueError):
        return False
    return (_utc(now) - _utc(first_at)).total_seconds() < window_seconds


def next_transient_retry(
    record: Optional[Mapping[str, Any]],
    *,
    now: datetime,
) -> dict[str, Any]:
    previous = record or {}
    return {
        "firstAt": previous.get("firstAt") or now.isoformat(),
        "lastAt": now.isoformat(),
        "count": int(previous.get("count") or 0) + 1,
    }


def transient_retry_at(
    now: datetime,
    retry_count: int,
    *,
    jitter: Callable[[float, float], float] = random.uniform,
) -> datetime:
    # Jitter keeps both design workers from retrying a recovering service in step.
    delay = min(
        TRANSIENT_RETRY_MAX_SECONDS,
        TRANSIENT_RETRY_BASE_SECONDS * 2 ** max(retry_count - 1, 0),
    )
    return now + timedelta(seconds=delay * jitter(0.8, 1.2))


def append_attempt_failure(
    history: Optional[Sequence[Mapping[str, Any]]],
    entry: Mapping[str, Any],
) -> list[dict[str, Any]]:
    previous = [dict(value) for value in history or () if isinstance(value, Mapping)]
    return [*previous, dict(entry)][-MAX_ATTEMPT_FAILURES:]
