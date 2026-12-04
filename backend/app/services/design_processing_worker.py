from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import logging
import json
import signal
import socket
import threading
import time
from typing import Iterable, Optional

from fastapi import HTTPException
from sqlalchemy import and_, case, or_
from sqlalchemy.orm import Session

from ..config import settings
from ..db import SessionLocal
from ..models import DesignProcessingItem, DesignProcessingJob
from ..monday_client import MondayItemUnavailable
from .auto_sync import get_monday_ingestion_access_token, utc_now
from .db_retry import is_postgres_deadlock, run_transaction_with_retry
from .design_processing_artifacts import (
    DesignArtifactStorage,
    SupabaseDesignArtifactStorage,
)
from .design_processing_locks import lock_design_processing_item_and_job
from .design_processing_observability import log_design_processing_event
from .design_processing_diagnostics import source_runtime_diagnostics
from .design_processing_failures import (
    ATTEMPT_FAILURES_KEY,
    TRANSIENT_RETRY_KEY,
    append_attempt_failure,
    is_transient_external_failure,
    next_transient_retry,
    transient_retry_allowed,
    transient_retry_at,
)
from .design_processing_policy import design_scope_exclusion
from .design_processing_pipeline import (
    AssetDownloader,
    ExecutionPolicy,
    run_analysis_pipeline,
    run_publication_pipeline,
)
from .design_processing_queue import (
    DesignProcessingMode,
    cancel_and_schedule_successor,
    execution_allowed_for_item,
    next_readiness_check_at,
    publication_allowed_for_item,
)
from .design_processing_state import (
    assign_next_execution,
    cancel_job,
    claim_job,
    desired_identity,
    execution_identity,
    fail_job,
    resume_execution,
    schedule_execution_retry,
    transition_to_readiness_wait,
)
from .design_processing_target import (
    DesignProcessingReadGateway,
    DesignProcessingTargetMismatch,
    MondayDesignProcessingReadGateway,
    refresh_current_target,
)
from .legacy_enquiry.llm import LegacyGeminiClient
from .legacy_enquiry.source_analysis_failures import SOURCE_ANALYSIS_REVIEW_KEY, SourceAnalysisReviewRequired
from .legacy_enquiry.source_documents import permanent_source_failure
from .gemini_requests import runtime_diagnostics
from .monday_item_availability import (
    availability_decision, availability_read_predicate, observe_item, observe_unavailable,
)


logger = logging.getLogger(__name__)


def _terminal_analysis_failure(job):
    """Snapshot safe terminal diagnostics before committing/expiring the row."""
    if job.status != "failed" or job.execution_kind == "publication":
        return None
    exhausted = job.attempt_count >= job.max_attempts
    source_review = (job.result_json or {}).get(SOURCE_ANALYSIS_REVIEW_KEY)
    message = ("Analysis failed & automatic retries exhausted" if exhausted
               else "Analysis failed & source rejection is permanent")
    if source_review is not None:
        message = "Analysis stopped for source review"
    return {
        "message": message,
        "board_id": job.board_id,
        "item_id": job.item_id,
        "job_id": str(job.id),
        "stage": job.stage,
        "attempt_count": job.attempt_count,
        "max_attempts": job.max_attempts,
        "automatic_retries_exhausted": exhausted,
        **({"source_analysis_review": source_review} if source_review is not None else {}),
    }


def _log_terminal_analysis_failure(fields):
    if fields is not None:
        log_design_processing_event(logger, "analysis_failed", level=logging.ERROR, **fields)


@dataclass(frozen=True, slots=True)
class DesignProcessingWorkerResult:
    recovered: int = 0
    claimed: int = 0
    analyzed: int = 0
    published: int = 0
    readiness_wait: int = 0
    redundant: int = 0
    retry_wait: int = 0
    deferred: int = 0
    failed: int = 0
    cancelled: int = 0


def _log_worker_batch(
    result: DesignProcessingWorkerResult,
    *,
    worker_id: str,
    mode: DesignProcessingMode,
) -> None:
    if not any(asdict(result).values()):
        return  # An idle poll every few seconds is not an event.
    log_design_processing_event(
        logger,
        "worker_batch",
        worker_id=worker_id,
        mode=mode,
        **asdict(result),
    )


def configure_worker_logging() -> None:
    """Show the worker's own INFO events (job outcomes, shutdown releases) on Render.

    Third-party libraries stay at WARNING so per-request HTTP logging is not emitted.
    Run with ``python -m``, this module logs as ``__main__`` rather than ``backend``.
    """
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    for name in ("backend", logger.name):
        logging.getLogger(name).setLevel(logging.INFO)


def default_worker_id() -> str:
    return (
        f"{socket.gethostname()}:{settings.design_processing_board_id}:"
        f"{time.time_ns()}"
    )


class WorkerShutdown(BaseException):
    """The platform asked this worker process to stop (for example, a deploy).

    A BaseException, like KeyboardInterrupt, so job failure handlers cannot
    record a platform stop as a failed attempt.
    """


_shutdown_requested = threading.Event()


def _request_shutdown(signum, frame) -> None:
    if _shutdown_requested.is_set():
        return  # Never interrupt the job release started by the first signal.
    _shutdown_requested.set()
    raise WorkerShutdown(signal.Signals(signum).name)


def _raise_if_shutting_down(exc: BaseException) -> None:
    # A stop signal can also kill the extraction child, surfacing as an ordinary
    # failure. That is still a platform stop, not a failed attempt.
    if _shutdown_requested.is_set():
        raise WorkerShutdown("shutdown during job failure handling") from exc


def _supports_skip_locked(db: Session) -> bool:
    return db.bind is not None and db.bind.dialect.name == "postgresql"


def _with_job_locks(db: Session, query, *, of=None):
    return query.with_for_update(skip_locked=True, of=of) if _supports_skip_locked(db) else query


def _claim_priority():
    """Publication work first, then items without AI Data, then re-analysis.

    One worker otherwise runs jobs strictly by due time: on 26 Nov 2026 item
    3390324091's 35-second publication waited 52 minutes behind a 113-source
    re-analysis of an item that already had AI Data.
    """
    analyzed_current = and_(
        DesignProcessingItem.latest_desired_input_revision == DesignProcessingItem.latest_analyzed_input_revision,
        DesignProcessingItem.latest_desired_pipeline_version == DesignProcessingItem.latest_analyzed_pipeline_version,
    )
    return case(
        (DesignProcessingJob.execution_kind == "publication", 0),
        (and_(DesignProcessingJob.execution_kind.is_(None), analyzed_current), 0),
        (DesignProcessingItem.latest_published_input_revision.is_(None), 1),
        else_=2,
    )


def _analysis_or_readiness_filter():
    return or_(
        DesignProcessingJob.execution_kind == "analysis",
        and_(
            DesignProcessingJob.execution_kind.is_(None),
            or_(
                DesignProcessingItem.latest_desired_input_revision.is_(None),
                DesignProcessingItem.latest_analyzed_input_revision.is_(None),
                DesignProcessingItem.latest_analyzed_input_revision
                != DesignProcessingItem.latest_desired_input_revision,
                DesignProcessingItem.latest_analyzed_pipeline_version
                != DesignProcessingItem.latest_desired_pipeline_version,
            ),
        ),
    )


def _load_item_for_job(
    db: Session,
    job: DesignProcessingJob,
) -> DesignProcessingItem:
    return db.query(DesignProcessingItem).filter(
        DesignProcessingItem.board_id == job.board_id,
        DesignProcessingItem.item_id == job.item_id,
    ).one()


class _ObservedDesignGateway:
    """Keep real target reads intact and retain their latest lifecycle evidence.

    Publication still performs every fresh target validation. Observations are
    persisted by the worker after its short workflow transaction, including when
    a failed validation rolls that transaction back.
    """

    def __init__(self, gateway, *, clock=utc_now):
        self.gateway, self.clock, self.observation = gateway, clock, None

    def __getattr__(self, name):
        return getattr(self.gateway, name)

    def fetch_target(self, item_id):
        started_at = self.clock()
        try:
            snapshot = self.gateway.fetch_target(item_id)
        except MondayItemUnavailable:
            self.observation = (str(item_id), None, started_at)
            raise
        if str(snapshot.item_id) == str(item_id):
            self.observation = (str(item_id), snapshot, started_at)
        return snapshot


def _observe_design_read(db, gateway, *, board_id, access_token, reject_stale=True):
    if gateway.observation is None:
        return None
    item_id, snapshot, started_at = gateway.observation
    if snapshot is None:
        row = observe_unavailable(db, board_id, item_id, access_token=access_token,
                                  observed_at=started_at)
    else:
        row = observe_item(db, board_id, {
            "id": snapshot.item_id, "state": snapshot.item_state,
            "board": {"id": snapshot.board_id}, "group": {"id": snapshot.group_id},
        }, access_token=access_token, observed_at=started_at)
    gateway.observation = None
    watermark = max((stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp
                     for stamp in (row.last_observed_at, row.last_event_at, row.last_attempted_at)
                     if stamp is not None), default=started_at)
    if watermark > started_at:
        if reject_stale:
            raise DesignProcessingTargetMismatch("availability_changed", "Newer item availability was observed")
        return row
    if snapshot is not None:
        from .specification_policy import specification_scope_exclusion
        if specification_scope_exclusion(snapshot) is not None:
            from .performance_specification import cancel_specification
            # The registered board owns the pending PDF, even after Monday
            # returns the item under a different board.
            cancel_specification(db, board_id, item_id, reason="item_outside_managed_scope")
    return row


def _hold_unavailable_job(db, item, job, decision, *, now, attempt_count=None):
    if job.status not in {"scheduled", "retry_wait", "running"}:
        return "not_claimed"
    if decision.state not in {"retired", "archived", "deleted", "out_of_board"} or decision.allowed:
        # Absence to this credential is a probe delay, not an extraction failure.
        job.status = "retry_wait"
        job.scheduled_for = job.next_retry_at = decision.next_check_at or now + timedelta(hours=1)
        job.locked_at = job.locked_by = job.heartbeat_at = None
        job.last_error = decision.reason
        job.updated_at = now
        if attempt_count is not None:
            job.attempt_count = attempt_count
        item.state = "analyzed" if job.execution_kind == "publication" else "scheduled"
        item.updated_at = now
        return "deferred"
    cancel_job(item, job, reason=decision.reason, now=now, item_state="ineligible")
    from .performance_specification import cancel_specification
    cancel_specification(db, item.board_id, item.item_id, reason=decision.reason)
    return "cancelled"


def _defer_missing_target(db, job_id, gateway, *, board_id, item_id, access_token,
                          now, attempt_count, worker_id):
    db.rollback()
    _observe_design_read(db, gateway, board_id=board_id, access_token=access_token, reject_stale=False)
    decision = availability_decision(db, board_id, item_id, access_token=access_token, now=now)
    item, job = lock_design_processing_item_and_job(db, job_id)
    if job is None or item is None:
        db.commit()
        return "missing"
    if job.status != "running" or job.locked_by != worker_id:
        db.commit()
        return "not_claimed"
    result = _hold_unavailable_job(db, item, job, decision, now=now, attempt_count=attempt_count)
    db.commit()
    return result


def claim_due_analysis_jobs(
    db: Session,
    *,
    worker_id: str,
    limit: int = 1,
    now: Optional[datetime] = None,
    mode: DesignProcessingMode = "enabled",
    allowlist_item_ids: Iterable[str] = (),
    access_token: Optional[str] = None,
) -> list[DesignProcessingJob]:
    if limit < 1:
        raise ValueError("limit must be at least 1")
    if mode == "off":
        return []
    claimed_at = now or utc_now()
    query = (
        db.query(DesignProcessingJob)
        .join(
            DesignProcessingItem,
            and_(
                DesignProcessingItem.board_id == DesignProcessingJob.board_id,
                DesignProcessingItem.item_id == DesignProcessingJob.item_id,
            ),
        )
        .filter(
            or_(
                and_(
                    DesignProcessingJob.status == "scheduled",
                    DesignProcessingJob.scheduled_for <= claimed_at,
                ),
                and_(
                    DesignProcessingJob.status == "retry_wait",
                    or_(
                        DesignProcessingJob.next_retry_at.is_(None),
                        DesignProcessingJob.next_retry_at <= claimed_at,
                    ),
                ),
            ),
            _analysis_or_readiness_filter(),
            availability_read_predicate(DesignProcessingJob.board_id, DesignProcessingJob.item_id,
                                        access_token=access_token, now=claimed_at),
        )
        .filter(DesignProcessingJob.item_id.in_([str(value) for value in allowlist_item_ids]) if mode == "allowlist" else True)
        .order_by(
            _claim_priority(),
            DesignProcessingJob.scheduled_for.asc(),
            DesignProcessingJob.created_at.asc(),
            DesignProcessingJob.id.asc(),
        )
        .limit(limit)
    )
    jobs = _with_job_locks(db, query).all()
    for job in jobs:
        claim_job(job, worker_id=worker_id, now=claimed_at)
    if jobs:
        db.commit()
    return jobs


def claim_due_design_processing_jobs(
    db: Session,
    *,
    worker_id: str,
    limit: int = 1,
    now: Optional[datetime] = None,
    mode: DesignProcessingMode = "enabled",
    allowlist_item_ids: Iterable[str] = (),
    access_token: Optional[str] = None,
) -> list[DesignProcessingJob]:
    if limit < 1:
        raise ValueError("limit must be at least 1")
    if mode == "off":
        return []
    claimed_at = now or utc_now()
    query = (
        db.query(DesignProcessingJob)
        .outerjoin(
            DesignProcessingItem,
            and_(
                DesignProcessingItem.board_id == DesignProcessingJob.board_id,
                DesignProcessingItem.item_id == DesignProcessingJob.item_id,
            ),
        )
        .filter(
            or_(
                and_(
                    DesignProcessingJob.status == "scheduled",
                    DesignProcessingJob.scheduled_for <= claimed_at,
                ),
                and_(
                    DesignProcessingJob.status == "retry_wait",
                    or_(
                        DesignProcessingJob.next_retry_at.is_(None),
                        DesignProcessingJob.next_retry_at <= claimed_at,
                    ),
                ),
            ),
            availability_read_predicate(DesignProcessingJob.board_id, DesignProcessingJob.item_id,
                                        access_token=access_token, now=claimed_at),
        )
        .filter(DesignProcessingJob.item_id.in_([str(value) for value in allowlist_item_ids]) if mode == "allowlist" else True)
        .order_by(
            _claim_priority(),
            DesignProcessingJob.scheduled_for.asc(),
            DesignProcessingJob.created_at.asc(),
            DesignProcessingJob.id.asc(),
        )
        .limit(limit)
    )
    # Lock only job rows: an item row on the nullable side of the join cannot be locked.
    jobs = _with_job_locks(db, query, of=DesignProcessingJob).all()
    for job in jobs:
        claim_job(job, worker_id=worker_id, now=claimed_at)
    if jobs:
        db.commit()
    return jobs


def heartbeat_design_processing_job(
    db: Session,
    job_id: object,
    *,
    worker_id: str,
    now: Optional[datetime] = None,
) -> bool:
    job = db.get(DesignProcessingJob, job_id)
    if job is None or job.status != "running" or job.locked_by != worker_id:
        return False
    heartbeat_at = now or utc_now()
    job.heartbeat_at = heartbeat_at
    job.updated_at = heartbeat_at
    db.commit()
    return True


def _heartbeat_until_stopped(
    job_id: object,
    *,
    worker_id: str,
    stop_event: threading.Event,
    interval_seconds: float,
) -> None:
    while not stop_event.wait(interval_seconds):
        heartbeat_db = SessionLocal()
        try:
            if not heartbeat_design_processing_job(
                heartbeat_db,
                job_id,
                worker_id=worker_id,
            ):
                return
        except Exception:
            heartbeat_db.rollback()
            logger.exception(
                "Unable to update heartbeat for design-processing job %s",
                job_id,
            )
        finally:
            heartbeat_db.close()


def _start_heartbeat(
    db: Session,
    job_id: object,
    *,
    worker_id: str,
    interval_seconds: float,
) -> tuple[Optional[threading.Event], Optional[threading.Thread]]:
    if not _supports_skip_locked(db) or interval_seconds <= 0:
        return None, None
    stop_event = threading.Event()
    thread = threading.Thread(
        target=_heartbeat_until_stopped,
        kwargs={
            "job_id": job_id,
            "worker_id": worker_id,
            "stop_event": stop_event,
            "interval_seconds": interval_seconds,
        },
        name=f"design-processing-heartbeat-{job_id}",
        daemon=True,
    )
    thread.start()
    return stop_event, thread


def _stop_heartbeat(
    stop_event: Optional[threading.Event],
    thread: Optional[threading.Thread],
) -> None:
    if stop_event is not None and thread is not None:
        stop_event.set()
        thread.join(timeout=5)


def _normal_retry_at(now: datetime, attempt_count: int) -> datetime:
    delay_seconds = min(3600, 60 * (2 ** max(attempt_count - 1, 0)))
    return now + timedelta(seconds=delay_seconds)


def _elapsed_seconds(now: datetime, started_at: datetime) -> float:
    normalized_start = (
        started_at.replace(tzinfo=timezone.utc)
        if started_at.tzinfo is None or started_at.utcoffset() is None
        else started_at.astimezone(timezone.utc)
    )
    normalized_now = (
        now.replace(tzinfo=timezone.utc)
        if now.tzinfo is None or now.utcoffset() is None
        else now.astimezone(timezone.utc)
    )
    return (normalized_now - normalized_start).total_seconds()


def _lease_is_expired(
    job: DesignProcessingJob,
    *,
    now: datetime,
    lease_timeout_seconds: int,
) -> bool:
    if job.status != "running" or job.locked_at is None:
        return job.status == "running" and job.locked_at is None
    lease_activity_at = job.heartbeat_at or job.locked_at
    return _elapsed_seconds(now, lease_activity_at) >= lease_timeout_seconds


def _is_analysis_or_readiness_job(
    item: DesignProcessingItem,
    job: DesignProcessingJob,
) -> bool:
    return job.execution_kind == "analysis" or (
        job.execution_kind is None
        and (
            item.latest_desired_input_revision is None
            or item.latest_analyzed_input_revision is None
            or item.latest_analyzed_input_revision
            != item.latest_desired_input_revision
            or item.latest_analyzed_pipeline_version
            != item.latest_desired_pipeline_version
        )
    )


def _defer_unlisted_execution(item, job, *, now):
    """Release an owned/expired lease without dropping the saved execution."""
    job.status = "scheduled"
    job.locked_at = job.locked_by = job.heartbeat_at = None
    job.next_retry_at = None
    job.updated_at = now
    item.state = "analyzed" if job.execution_kind == "publication" else "scheduled"
    item.updated_at = now


def _recover_locked_expired_job(
    db: Session,
    item: DesignProcessingItem,
    job: DesignProcessingJob,
    *,
    mode: DesignProcessingMode,
    allowlist_item_ids: Iterable[str],
    now: datetime,
    reason: str = "Worker lease expired",
    retry_at: Optional[datetime] = None,
) -> None:
    identity = execution_identity(job)
    execution_kind = job.execution_kind or "analysis"
    execution_allowed = execution_allowed_for_item(
        mode=mode,
        execution_kind=execution_kind,
        item_id=item.item_id,
        allowlist_item_ids=allowlist_item_ids,
    )
    if not execution_allowed:
        if mode == "allowlist":
            _defer_unlisted_execution(item, job, now=now)
            return
        cancel_job(
            item,
            job,
            reason="expired lease is disallowed by current operational policy",
            now=now,
            item_state=(
                "analyzed"
                if execution_kind == "publication"
                else item.state
                if item.state in {"waiting_for_name", "waiting_for_email"}
                else "scheduled"
            ),
        )
    elif identity is not None and identity != desired_identity(item):
        readiness_stage = (
            item.state
            if item.state in {"waiting_for_name", "waiting_for_email"}
            else None
        )
        cancel_and_schedule_successor(
            db,
            item,
            job,
            trigger_type="expired_lease_superseded",
            readiness_stage=readiness_stage,
            now=now,
        )
    elif identity is None:
        job.status = "scheduled"
        job.scheduled_for = retry_at or now
        job.next_retry_at = None
        job.locked_at = None
        job.locked_by = None
        job.heartbeat_at = None
        job.last_error = f"{reason} during readiness validation"
        job.updated_at = now
    elif job.attempt_count >= job.max_attempts:
        fail_job(item, job, error=reason, now=now)
    else:
        schedule_execution_retry(
            item,
            job,
            scheduled_for=retry_at or now,
            error=reason,
            now=now,
        )


def recover_expired_analysis_leases(
    db: Session,
    *,
    lease_timeout_seconds: int = 3600,
    limit: int = 100,
    mode: DesignProcessingMode = "enabled",
    allowlist_item_ids: Iterable[str] = (),
    now: Optional[datetime] = None,
) -> int:
    if lease_timeout_seconds < 1:
        raise ValueError("lease_timeout_seconds must be positive")
    recovered_at = now or utc_now()
    cutoff = recovered_at - timedelta(seconds=lease_timeout_seconds)
    query = (
        db.query(DesignProcessingJob)
        .join(
            DesignProcessingItem,
            and_(
                DesignProcessingItem.board_id == DesignProcessingJob.board_id,
                DesignProcessingItem.item_id == DesignProcessingJob.item_id,
            ),
        )
        .filter(
            DesignProcessingJob.status == "running",
            _analysis_or_readiness_filter(),
            or_(
                DesignProcessingJob.locked_at.is_(None),
                DesignProcessingJob.heartbeat_at <= cutoff,
                and_(
                    DesignProcessingJob.heartbeat_at.is_(None),
                    DesignProcessingJob.locked_at <= cutoff,
                ),
            ),
        )
        .order_by(DesignProcessingJob.locked_at.asc())
        .limit(limit)
    )
    job_ids = [job_id for (job_id,) in query.with_entities(DesignProcessingJob.id)]
    recovered = 0
    terminal_failures = []
    for job_id in job_ids:
        item, job = lock_design_processing_item_and_job(db, job_id)
        if item is None or job is None:
            continue
        if not _lease_is_expired(
            job,
            now=recovered_at,
            lease_timeout_seconds=lease_timeout_seconds,
        ) or not _is_analysis_or_readiness_job(item, job):
            continue
        _recover_locked_expired_job(
            db,
            item,
            job,
            mode=mode,
            allowlist_item_ids=allowlist_item_ids,
            now=recovered_at,
        )
        terminal_failures.append(_terminal_analysis_failure(job))
        recovered += 1
    if job_ids:
        db.commit()
        for fields in terminal_failures:
            _log_terminal_analysis_failure(fields)
    return recovered


def recover_expired_design_processing_leases(
    db: Session,
    *,
    lease_timeout_seconds: int = 3600,
    limit: int = 100,
    mode: DesignProcessingMode = "enabled",
    allowlist_item_ids: Iterable[str] = (),
    now: Optional[datetime] = None,
) -> int:
    if lease_timeout_seconds < 1:
        raise ValueError("lease_timeout_seconds must be positive")
    recovered_at = now or utc_now()
    cutoff = recovered_at - timedelta(seconds=lease_timeout_seconds)
    query = (
        db.query(DesignProcessingJob)
        .filter(
            DesignProcessingJob.status == "running",
            or_(
                DesignProcessingJob.locked_at.is_(None),
                DesignProcessingJob.heartbeat_at <= cutoff,
                and_(
                    DesignProcessingJob.heartbeat_at.is_(None),
                    DesignProcessingJob.locked_at <= cutoff,
                ),
            ),
        )
        .order_by(DesignProcessingJob.locked_at.asc())
        .limit(limit)
    )
    job_ids = [job_id for (job_id,) in query.with_entities(DesignProcessingJob.id)]
    recovered = 0
    terminal_failures = []
    for job_id in job_ids:
        item, job = lock_design_processing_item_and_job(db, job_id)
        if item is None or job is None or not _lease_is_expired(
            job,
            now=recovered_at,
            lease_timeout_seconds=lease_timeout_seconds,
        ):
            continue
        _recover_locked_expired_job(
            db,
            item,
            job,
            mode=mode,
            allowlist_item_ids=allowlist_item_ids,
            now=recovered_at,
        )
        terminal_failures.append(_terminal_analysis_failure(job))
        recovered += 1
    if job_ids:
        db.commit()
        for fields in terminal_failures:
            _log_terminal_analysis_failure(fields)
    return recovered


SHUTDOWN_RELEASE_REASON = "Worker stopped by platform shutdown"


def release_jobs_for_shutdown(
    db: Session,
    *,
    worker_id: str,
    mode: DesignProcessingMode = "enabled",
    allowlist_item_ids: Iterable[str] = (),
    attempts_at_claim: Optional[dict[object, int]] = None,
    now: Optional[datetime] = None,
) -> int:
    """Return this worker's running jobs to the queue instead of stranding their leases.

    A platform stop is not a job failure: the attempt it started is refunded and
    the job keeps its queue position. Policy, supersession and readiness rules are
    the same as lease recovery. Without a claim-time count, no attempt began.
    """
    released_at = now or utc_now()
    db.rollback()
    job_ids = [job_id for (job_id,) in db.query(DesignProcessingJob.id).filter(
        DesignProcessingJob.status == "running",
        DesignProcessingJob.locked_by == worker_id,
    )]
    released = 0
    for job_id in job_ids:
        item, job = lock_design_processing_item_and_job(db, job_id)
        if item is None or job is None or job.status != "running" or job.locked_by != worker_id:
            continue
        claimed_attempts = (attempts_at_claim or {}).get(job_id)
        if claimed_attempts is not None and job.attempt_count > claimed_attempts:
            job.attempt_count = claimed_attempts
        _recover_locked_expired_job(
            db,
            item,
            job,
            mode=mode,
            allowlist_item_ids=allowlist_item_ids,
            now=released_at,
            reason=SHUTDOWN_RELEASE_REASON,
            retry_at=job.scheduled_for or released_at,
        )
        released += 1
        log_design_processing_event(
            logger,
            "worker_shutdown_release",
            worker_id=worker_id,
            board_id=job.board_id,
            item_id=job.item_id,
            job_id=str(job.id),
            status=job.status,
            attempt_count=job.attempt_count,
        )
    db.commit()
    return released


def _cancel_or_replace_mismatched_job(
    db: Session,
    job_id: object,
    *,
    worker_id: str,
    gateway: DesignProcessingReadGateway,
    mode: DesignProcessingMode,
    execution_policy: Optional[ExecutionPolicy],
    now: datetime,
) -> str:
    item, job = lock_design_processing_item_and_job(db, job_id)
    if job is None:
        db.rollback()
        return "missing"
    if item is None:
        db.rollback()
        return "missing"
    if job.status != "running" or job.locked_by != worker_id:
        db.rollback()
        return "not_claimed"
    if mode == "allowlist" and not execution_allowed_for_item(
        mode=mode, execution_kind=job.execution_kind or "analysis", item_id=item.item_id,
        allowlist_item_ids=settings.design_processing_allowlist_item_ids,
    ):
        _defer_unlisted_execution(item, job, now=now)
        db.commit()
        return "deferred"
    refreshed = refresh_current_target(
        item,
        gateway=gateway,
        pipeline_version=settings.design_processing_pipeline_version,
        expected_board_id=str(settings.design_processing_board_id),
        expected_group_id=str(settings.design_processing_landing_group_id),
        now=now,
        active_job=job,
    )
    execution_kind = job.execution_kind or "analysis"
    execution_allowed = (
        execution_policy(execution_kind, item.item_id)
        if execution_policy is not None
        else execution_allowed_for_item(
            mode=mode,
            execution_kind=execution_kind,
            item_id=item.item_id,
            allowlist_item_ids=settings.design_processing_allowlist_item_ids,
        )
    )
    if not execution_allowed:
        if mode == "allowlist":
            _defer_unlisted_execution(item, job, now=now)
            db.commit()
            return "deferred"
        cancel_job(
            item,
            job,
            reason="current operational policy no longer permits this execution",
            now=now,
            item_state=(
                "analyzed"
                if execution_kind == "publication" and refreshed.readiness == "ready"
                else refreshed.readiness
                if refreshed.readiness != "ready"
                else "scheduled"
            ),
        )
        db.commit()
        return "cancelled"
    if refreshed.readiness == "ineligible":
        cancel_job(
            item,
            job,
            reason=design_scope_exclusion(
                refreshed.snapshot, expected_board_id=str(settings.design_processing_board_id),
                landing_group_id=str(settings.design_processing_landing_group_id),
            ) or "ineligible",
            now=now,
            item_state="ineligible",
        )
        db.commit()
        return "cancelled"

    readiness_stage = (
        refreshed.readiness if refreshed.readiness != "ready" else None
    )
    identity = execution_identity(job)
    if identity is None:
        cancel_job(
            item,
            job,
            reason="unassigned execution target changed during validation",
            now=now,
            item_state=readiness_stage or "scheduled",
        )
    elif identity == desired_identity(item):
        item.supersession_requested_at = None
        if job.attempt_count >= job.max_attempts:
            fail_job(
                item,
                job,
                error="execution target changed during validation",
                now=now,
            )
            terminal_failure = _terminal_analysis_failure(job)
            db.commit()
            _log_terminal_analysis_failure(terminal_failure)
            return "failed"
        schedule_execution_retry(
            item,
            job,
            scheduled_for=now,
            error="execution target changed during validation; refreshed target is current",
            now=now,
        )
        db.commit()
        return "retry_wait"
    else:
        cancel_and_schedule_successor(
            db,
            item,
            job,
            trigger_type="execution_superseded",
            readiness_stage=readiness_stage,
            now=now,
        )
    db.commit()
    return "cancelled"


def _record_execution_failure(
    db: Session,
    job_id: object,
    *,
    worker_id: str,
    error: str,
    now: datetime,
    source_manifest=None,
    evidence_failure=None,
    source_review=None,
    error_type: Optional[str] = None,
    transient: bool = False,
    attempts_before: Optional[int] = None,
) -> str:
    item, job = lock_design_processing_item_and_job(db, job_id)
    if job is None:
        db.rollback()
        return "missing"
    if item is None:
        db.rollback()
        return "missing"
    if job.status != "running" or job.locked_by != worker_id:
        db.rollback()
        return "not_claimed"
    diagnostics = dict(job.result_json or {})
    if source_manifest is not None:
        diagnostics["sourceExtractionFailure"] = source_manifest
    if evidence_failure is not None:
        diagnostics["specificationEvidenceFailure"] = evidence_failure
    if source_review is not None:
        diagnostics[SOURCE_ANALYSIS_REVIEW_KEY] = source_review
    else:
        diagnostics.pop(SOURCE_ANALYSIS_REVIEW_KEY, None)
    # Retrying cannot change a byte-level rejection or a source-review decision.
    permanent = source_review is not None or permanent_source_failure(source_manifest)
    transient_record = diagnostics.get(TRANSIENT_RETRY_KEY)
    # Publication is idempotent, so a Storage/Monday outage is not evidence against
    # it. Within the window it keeps its normal attempts for failures a retry may
    # not fix (4 December: job 369774f4 needed all three during a Storage stall).
    refund_attempt = (
        transient
        and not permanent
        and attempts_before is not None
        and job.execution_kind == "publication"
        and execution_identity(job) is not None
        and transient_retry_allowed(
            transient_record,
            now=now,
            window_seconds=settings.design_processing_transient_retry_window_seconds,
        )
    )
    stage = job.stage
    attempt_elapsed = (
        round(_elapsed_seconds(now, job.locked_at), 1) if job.locked_at is not None else None
    )
    # An unassigned execution's attempt is counted below rather than at claim.
    attempt_number = job.attempt_count + (1 if execution_identity(job) is None else 0)
    diagnostics[ATTEMPT_FAILURES_KEY] = append_attempt_failure(
        diagnostics.get(ATTEMPT_FAILURES_KEY),
        {
            "attempt": attempt_number,
            "at": now.isoformat(),
            "executionKind": job.execution_kind,
            "stage": stage,
            "errorType": error_type,
            "error": error[:500],
            "transient": transient,
            "counted": not refund_attempt,
        },
    )
    if refund_attempt:
        transient_record = next_transient_retry(transient_record, now=now)
        diagnostics[TRANSIENT_RETRY_KEY] = transient_record
    if diagnostics != (job.result_json or {}):
        job.result_json = diagnostics
    if refund_attempt:
        job.attempt_count = min(job.attempt_count, attempts_before)
        schedule_execution_retry(
            item,
            job,
            scheduled_for=transient_retry_at(now, transient_record["count"]),
            error=error,
            now=now,
        )
        outcome = "retry_wait"
    elif execution_identity(job) is None:
        job.attempt_count += 1
        job.last_error = error
        job.locked_at = None
        job.locked_by = None
        job.heartbeat_at = None
        job.updated_at = now
        if permanent or job.attempt_count >= job.max_attempts:
            job.status = "failed"
            job.completed_at = now
            item.state = "failed"
            item.updated_at = now
            outcome = "failed"
        else:
            job.status = "retry_wait"
            job.scheduled_for = _normal_retry_at(now, job.attempt_count)
            job.next_retry_at = job.scheduled_for
            item.state = "scheduled"
            item.updated_at = now
            outcome = "retry_wait"
    elif permanent or job.attempt_count >= job.max_attempts:
        fail_job(item, job, error=error, now=now)
        outcome = "failed"
    else:
        schedule_execution_retry(
            item,
            job,
            scheduled_for=_normal_retry_at(now, job.attempt_count),
            error=error,
            now=now,
        )
        outcome = "retry_wait"
    terminal_failure = _terminal_analysis_failure(job)
    transient_event = (
        {
            "board_id": job.board_id,
            "item_id": job.item_id,
            "job_id": str(job.id),
            "execution_kind": job.execution_kind,
            "stage": stage,
            "error_type": error_type,
            "error": error[:300],
            "attempt_refunded": refund_attempt,
            "attempt_count": job.attempt_count,
            "max_attempts": job.max_attempts,
            "transient_retry_count": (transient_record or {}).get("count"),
            "attempt_elapsed_seconds": attempt_elapsed,
            "outcome": outcome,
            "retry_at": (
                job.scheduled_for.isoformat()
                if outcome == "retry_wait" and job.scheduled_for is not None
                else None
            ),
        }
        if transient
        else None
    )
    db.commit()
    _log_terminal_analysis_failure(terminal_failure)
    if transient_event is not None:
        log_design_processing_event(
            logger,
            "transient_failure",
            level=logging.ERROR if outcome == "failed" else logging.WARNING,
            **transient_event,
        )
    return outcome


def _record_execution_failure_safely(
    db: Session,
    job_id: object,
    *,
    worker_id: str,
    error: str,
    source_manifest=None,
    evidence_failure=None,
    source_review=None,
    error_type: Optional[str] = None,
    transient: bool = False,
    attempts_before: Optional[int] = None,
) -> str:
    try:
        return run_transaction_with_retry(
            db,
            lambda: _record_execution_failure(
                db,
                job_id,
                worker_id=worker_id,
                error=error,
                now=utc_now(),
                source_manifest=source_manifest,
                evidence_failure=evidence_failure,
                source_review=source_review,
                error_type=error_type,
                transient=transient,
                attempts_before=attempts_before,
            ),
            operation_name=f"record design-processing job {job_id} failure",
            retry_if=is_postgres_deadlock,
        )
    except Exception:
        db.rollback()
        logger.exception(
            "Unable to persist failure state for design-processing job %s",
            job_id,
        )
        return "failed"


def execute_claimed_analysis_job(
    db: Session,
    job_id: object,
    *,
    worker_id: str,
    access_token: str,
    gateway: DesignProcessingReadGateway,
    analysis_client: LegacyGeminiClient,
    artifact_storage: DesignArtifactStorage,
    mode: DesignProcessingMode,
    execution_policy: Optional[ExecutionPolicy] = None,
    downloader: Optional[AssetDownloader] = None,
    now: Optional[datetime] = None,
    heartbeat_interval_seconds: float = 60.0,
) -> str:
    execution_now = now or utc_now()
    job = db.get(DesignProcessingJob, job_id)
    if job is None:
        return "missing"
    if job.status != "running" or job.locked_by != worker_id:
        return "not_claimed"
    item = _load_item_for_job(db, job)
    registered_board_id, registered_item_id = str(item.board_id), str(item.item_id)
    attempts_before = job.attempt_count
    def policy_allows(execution_kind: str) -> bool:
        if execution_policy is not None:
            return execution_policy(execution_kind, item.item_id)
        return execution_allowed_for_item(
            mode=mode,
            execution_kind=execution_kind,
            item_id=item.item_id,
            allowlist_item_ids=settings.design_processing_allowlist_item_ids,
        )

    publication_allowed = policy_allows("publication")

    if not policy_allows("analysis"):
        if mode == "allowlist":
            _defer_unlisted_execution(item, job, now=execution_now)
            db.commit()
            return "deferred"
        cancel_job(
            item,
            job,
            reason="design processing is disabled",
            now=execution_now,
            item_state=(
                item.state
                if item.state in {"waiting_for_name", "waiting_for_email"}
                else "scheduled"
            ),
        )
        db.commit()
        return "cancelled"

    decision = availability_decision(db, registered_board_id, registered_item_id,
                                     access_token=access_token, now=execution_now)
    if not decision.allowed:
        outcome = _hold_unavailable_job(db, item, job, decision, now=execution_now)
        db.commit()
        return outcome
    gateway = _ObservedDesignGateway(gateway, clock=lambda: now or utc_now())
    try:
        if execution_identity(job) is None:
            refreshed = refresh_current_target(
                item,
                gateway=gateway,
                pipeline_version=settings.design_processing_pipeline_version,
                expected_board_id=str(settings.design_processing_board_id),
                expected_group_id=str(settings.design_processing_landing_group_id),
                now=execution_now,
                active_job=job,
            )
            _observe_design_read(db, gateway, board_id=registered_board_id, access_token=access_token)
            current_availability = availability_decision(db, registered_board_id, registered_item_id,
                access_token=access_token, now=execution_now)
            if not current_availability.allowed:
                outcome = _hold_unavailable_job(db, item, job, current_availability, now=execution_now)
                db.commit()
                return outcome
            if refreshed.readiness == "ineligible":
                cancel_job(
                    item,
                    job,
                    reason=design_scope_exclusion(
                        refreshed.snapshot, expected_board_id=str(settings.design_processing_board_id),
                        landing_group_id=str(settings.design_processing_landing_group_id),
                    ) or "ineligible",
                    now=execution_now,
                    item_state="ineligible",
                )
                db.commit()
                return "cancelled"
            if refreshed.readiness in {"waiting_for_name", "waiting_for_email"}:
                scheduled_for = next_readiness_check_at(
                    execution_now,
                    job.readiness_check_count,
                    initial_interval_seconds=(
                        settings.design_processing_readiness_initial_interval_seconds
                    ),
                    maximum_interval_seconds=(
                        settings.design_processing_readiness_max_interval_seconds
                    ),
                )
                transition_to_readiness_wait(
                    item,
                    job,
                    missing_name=refreshed.readiness == "waiting_for_name",
                    missing_email=refreshed.readiness == "waiting_for_email",
                    scheduled_for=scheduled_for,
                    now=execution_now,
                )
                if _elapsed_seconds(
                    execution_now,
                    job.created_at,
                ) >= settings.design_processing_readiness_alert_threshold_seconds:
                    log_design_processing_event(
                        logger,
                        "readiness_alert",
                        level=logging.WARNING,
                        board_id=item.board_id,
                        item_id=item.item_id,
                        job_id=str(job.id),
                        stage=job.stage,
                        readiness_check_count=job.readiness_check_count,
                        readiness_age_seconds=_elapsed_seconds(
                            execution_now,
                            job.created_at,
                        ),
                    )
                db.commit()
                return "readiness_wait"
            obligation = assign_next_execution(
                item,
                job,
                worker_id=worker_id,
                publication_allowed=publication_allowed,
                now=execution_now,
            )
            db.commit()
            if obligation is None:
                return "redundant"
        else:
            if job.execution_kind == "publication" and not publication_allowed:
                cancel_job(
                    item,
                    job,
                    reason="publication is not permitted by the current mode",
                    now=execution_now,
                    item_state="analyzed",
                )
                db.commit()
                return "cancelled"
            if execution_identity(job) != desired_identity(item):
                # Newer input arrived while this execution awaited its retry.
                # Reconcile it instead of failing resume_execution on every claim.
                raise DesignProcessingTargetMismatch(
                    "stored_identity_changed", "execution identity has been superseded")
            obligation = resume_execution(
                item,
                job,
                worker_id=worker_id,
                publication_allowed=publication_allowed,
                now=execution_now,
            )
            db.commit()

        stop_event, heartbeat_thread = _start_heartbeat(
            db,
            job_id,
            worker_id=worker_id,
            interval_seconds=heartbeat_interval_seconds,
        )
        def run_pipeline() -> str:
            if obligation == "publication":
                return run_publication_pipeline(
                    db,
                    job_id,
                    worker_id=worker_id,
                    gateway=gateway,
                    artifact_storage=artifact_storage,
                    pipeline_version=settings.design_processing_pipeline_version,
                    expected_board_id=str(settings.design_processing_board_id),
                    expected_group_id=str(settings.design_processing_landing_group_id),
                    mode=mode,
                    allowlist_item_ids=settings.design_processing_allowlist_item_ids,
                    execution_policy=execution_policy,
                )
            return run_analysis_pipeline(
                db,
                job_id,
                worker_id=worker_id,
                access_token=access_token,
                gateway=gateway,
                analysis_client=analysis_client,
                artifact_storage=artifact_storage,
                artifact_bucket=settings.design_processing_artifact_bucket,
                pipeline_version=settings.design_processing_pipeline_version,
                expected_board_id=str(settings.design_processing_board_id),
                expected_group_id=str(settings.design_processing_landing_group_id),
                mode=mode,
                allowlist_item_ids=settings.design_processing_allowlist_item_ids,
                execution_policy=execution_policy,
                downloader=downloader,
            )

        try:
            outcome = run_transaction_with_retry(
                db,
                run_pipeline,
                operation_name=f"execute design-processing job {job_id}",
                retry_if=is_postgres_deadlock,
            )
            # Both pipelines commit a terminal job before returning. A newer event
            # (e.g. the webhook for deleting prior assets) has its own reconciliation
            # and must not relabel this committed outcome as "not_claimed".
            _observe_design_read(db, gateway, board_id=registered_board_id, access_token=access_token,
                                 reject_stale=False)
            db.commit()
            return outcome
        finally:
            _stop_heartbeat(stop_event, heartbeat_thread)
    except MondayItemUnavailable:
        return _defer_missing_target(db, job_id, gateway, board_id=registered_board_id,
            item_id=registered_item_id, access_token=access_token, now=now or utc_now(),
            attempt_count=attempts_before, worker_id=worker_id)
    except DesignProcessingTargetMismatch as mismatch:
        db.rollback()
        # Recovery paths only persist the read; availability_decision and the
        # reconciliation below already account for any newer observation.
        _observe_design_read(db, gateway, board_id=registered_board_id, access_token=access_token,
                             reject_stale=False)
        decision = availability_decision(db, registered_board_id, registered_item_id,
                                         access_token=access_token, now=now or utc_now())
        if not decision.allowed:
            current_item, current_job = lock_design_processing_item_and_job(db, job_id)
            if current_job is None or current_item is None:
                db.commit()
                return "missing"
            if current_job.status != "running" or current_job.locked_by != worker_id:
                db.commit()
                return "not_claimed"
            outcome = _hold_unavailable_job(db, current_item, current_job,
                decision, now=now or utc_now(), attempt_count=attempts_before)
            db.commit()
            return outcome
        db.commit()
        try:
            outcome = run_transaction_with_retry(
                db,
                lambda: _cancel_or_replace_mismatched_job(
                    db,
                    job_id,
                    worker_id=worker_id,
                    gateway=gateway,
                    mode=mode,
                    execution_policy=execution_policy,
                    now=utc_now(),
                ),
                operation_name=f"reconcile design-processing job {job_id}",
                retry_if=is_postgres_deadlock,
            )
            _observe_design_read(db, gateway, board_id=registered_board_id, access_token=access_token,
                                 reject_stale=False)
            db.commit()
            return outcome
        except MondayItemUnavailable:
            return _defer_missing_target(db, job_id, gateway, board_id=registered_board_id,
                item_id=registered_item_id, access_token=access_token, now=now or utc_now(),
                attempt_count=attempts_before, worker_id=worker_id)
        except Exception as recovery_exc:
            db.rollback()
            logger.exception(
                "Unable to reconcile mismatched design-processing job %s",
                job_id,
            )
            return _record_execution_failure_safely(
                db,
                job_id,
                worker_id=worker_id,
                error=f"{mismatch}; mismatch recovery failed: {recovery_exc}"[:2000],
                error_type=type(recovery_exc).__name__,
            )
    except Exception as exc:
        db.rollback()
        _raise_if_shutting_down(exc)
        _observe_design_read(db, gateway, board_id=registered_board_id, access_token=access_token,
                             reject_stale=False)
        db.commit()
        # An external call can fail at the same time that the item is completed.
        # Prefer cancellation to scheduling another attempt when that is known.
        try:
            if isinstance(exc, HTTPException):
                raise exc  # Auth/API errors do not justify another target lookup.
            current = gateway.fetch_target(str(job.item_id))
            _observe_design_read(db, gateway, board_id=registered_board_id, access_token=access_token,
                                 reject_stale=False)
            db.commit()
            exclusion = design_scope_exclusion(
                current, expected_board_id=str(settings.design_processing_board_id),
                landing_group_id=str(settings.design_processing_landing_group_id),
            )
            if exclusion is not None:
                return _cancel_or_replace_mismatched_job(
                    db, job_id, worker_id=worker_id, gateway=gateway,
                    mode=mode, execution_policy=execution_policy, now=utc_now(),
                )
        except MondayItemUnavailable:
            return _defer_missing_target(db, job_id, gateway, board_id=registered_board_id,
                item_id=registered_item_id, access_token=access_token, now=now or utc_now(),
                attempt_count=attempts_before, worker_id=worker_id)
        except Exception:
            db.rollback()
            logger.warning("Could not check current eligibility after job %s failed", job_id)
        transient = is_transient_external_failure(exc)
        if not transient:
            logger.exception("Design-processing job %s failed runtime=%s", job_id, json.dumps({
                "worker_id": worker_id,
                **runtime_diagnostics(settings.design_processing_extraction_model, settings.design_processing_thinking_level),
                **source_runtime_diagnostics(),
            }))
        # A known Storage/Monday outage is reported by the one-line transient_failure
        # event; its traceback is only worth logging once retries are exhausted.
        outcome = _record_execution_failure_safely(
            db,
            job_id,
            worker_id=worker_id,
            error=str(exc)[:2000],
            source_manifest=getattr(exc, "manifest", None),
            evidence_failure=getattr(exc, "evidence_failure", None),
            source_review=exc.details if isinstance(exc, SourceAnalysisReviewRequired) else None,
            error_type=type(exc).__name__,
            transient=transient,
            attempts_before=attempts_before,
        )
        if transient and outcome == "failed":
            logger.error("Design-processing job %s failed after transient errors", job_id, exc_info=exc)
        return outcome


def execute_claimed_design_processing_job(
    db: Session,
    job_id: object,
    **kwargs,
) -> str:
    return execute_claimed_analysis_job(db, job_id, **kwargs)


def run_worker_once(
    db: Session,
    *,
    worker_id: Optional[str] = None,
    access_token: Optional[str] = None,
    gateway: Optional[DesignProcessingReadGateway] = None,
    analysis_client: Optional[LegacyGeminiClient] = None,
    artifact_storage: Optional[DesignArtifactStorage] = None,
    downloader: Optional[AssetDownloader] = None,
    mode: Optional[DesignProcessingMode] = None,
    execution_policy: Optional[ExecutionPolicy] = None,
    claim_limit: int = 1,
    recover_leases: bool = True,
    lease_timeout_seconds: int = 3600,
    heartbeat_interval_seconds: float = 60.0,
) -> DesignProcessingWorkerResult:
    configured_mode: DesignProcessingMode = mode or settings.design_processing_mode
    resolved_worker_id = worker_id or default_worker_id()
    runtime_policy = execution_policy
    if runtime_policy is None and mode is None:
        runtime_policy = lambda execution_kind, item_id: execution_allowed_for_item(
            mode=settings.design_processing_mode,
            execution_kind=execution_kind,
            item_id=item_id,
            allowlist_item_ids=settings.design_processing_allowlist_item_ids,
        )
    recovered = (
        recover_expired_design_processing_leases(
            db,
            lease_timeout_seconds=lease_timeout_seconds,
            mode=configured_mode,
            allowlist_item_ids=settings.design_processing_allowlist_item_ids,
        )
        if recover_leases
        else 0
    )
    if configured_mode == "off":
        result = DesignProcessingWorkerResult(
            recovered=recovered,
            cancelled=recovered,
        )
        _log_worker_batch(
            result,
            worker_id=resolved_worker_id,
            mode=configured_mode,
        )
        return result
    token = access_token or get_monday_ingestion_access_token()
    read_gateway = gateway or MondayDesignProcessingReadGateway(
        access_token=token,
        project_board_id=str(settings.design_processing_project_board_id),
    )
    client = analysis_client or LegacyGeminiClient(
        settings.design_processing_extraction_model,
        thinking_level=settings.design_processing_thinking_level,
    )
    storage = artifact_storage or SupabaseDesignArtifactStorage()
    attempts_at_claim: dict[object, int] = {}
    outcomes: dict[str, int] = {}
    try:
        jobs = claim_due_design_processing_jobs(
            db,
            worker_id=resolved_worker_id,
            limit=claim_limit,
            mode=configured_mode,
            allowlist_item_ids=settings.design_processing_allowlist_item_ids,
            access_token=token,
        )
        attempts_at_claim.update((job.id, job.attempt_count) for job in jobs)
        for job in jobs:
            try:
                outcome = execute_claimed_design_processing_job(
                    db,
                    job.id,
                    worker_id=resolved_worker_id,
                    access_token=token,
                    gateway=read_gateway,
                    analysis_client=client,
                    artifact_storage=storage,
                    mode=configured_mode,
                    execution_policy=runtime_policy,
                    downloader=downloader,
                    heartbeat_interval_seconds=heartbeat_interval_seconds,
                )
            except Exception as exc:
                db.rollback()
                _raise_if_shutting_down(exc)
                logger.exception(
                    "Unhandled error while executing design-processing job %s",
                    job.id,
                )
                outcome = _record_execution_failure_safely(
                    db,
                    job.id,
                    worker_id=resolved_worker_id,
                    error=str(exc)[:2000],
                    error_type=type(exc).__name__,
                )
            outcomes[outcome] = outcomes.get(outcome, 0) + 1
            log_design_processing_event(
                logger,
                "worker_job_outcome",
                worker_id=resolved_worker_id,
                board_id=job.board_id,
                item_id=job.item_id,
                job_id=str(job.id),
                execution_kind=job.execution_kind,
                outcome=outcome,
            )
    except WorkerShutdown:
        try:
            release_jobs_for_shutdown(
                db,
                worker_id=resolved_worker_id,
                mode=configured_mode,
                allowlist_item_ids=settings.design_processing_allowlist_item_ids,
                attempts_at_claim=attempts_at_claim,
            )
        except Exception:
            db.rollback()
            logger.exception("Unable to release design-processing jobs at shutdown; their leases will expire")
        raise
    result = DesignProcessingWorkerResult(
        recovered=recovered,
        claimed=len(jobs),
        analyzed=outcomes.get("analyzed", 0),
        published=outcomes.get("published", 0),
        readiness_wait=outcomes.get("readiness_wait", 0),
        redundant=outcomes.get("redundant", 0),
        retry_wait=outcomes.get("retry_wait", 0),
        deferred=outcomes.get("deferred", 0),
        failed=outcomes.get("failed", 0),
        cancelled=outcomes.get("cancelled", 0),
    )
    _log_worker_batch(
        result,
        worker_id=resolved_worker_id,
        mode=configured_mode,
    )
    return result


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run the durable design-processing worker",
    )
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--worker-id")
    parser.add_argument("--claim-limit", type=int, default=1)
    parser.add_argument("--lease-timeout-seconds", type=int, default=3600)
    parser.add_argument("--heartbeat-interval-seconds", type=float, default=60.0)
    parser.add_argument("--poll-interval-seconds", type=float, default=5.0)
    args = parser.parse_args()
    configure_worker_logging()
    if not settings.design_processing_worker_enabled:
        logger.info("Design-processing worker is disabled")
        return 0
    worker_id = args.worker_id or default_worker_id()
    print(json.dumps({"event": "design_extraction_runtime", "worker_id": worker_id,
                     **source_runtime_diagnostics(), **runtime_diagnostics(
        settings.design_processing_extraction_model, settings.design_processing_thinking_level,
        LegacyGeminiClient(settings.design_processing_extraction_model,
                           thinking_level=settings.design_processing_thinking_level).parameter_extraction_config.response_json_schema,
    )}), flush=True)
    # Render sends SIGTERM on deploy/restart and SIGKILLs after its grace period.
    for stop_signal in (signal.SIGTERM, signal.SIGINT):
        signal.signal(stop_signal, _request_shutdown)
    try:
        while True:
            db = SessionLocal()
            try:
                run_worker_once(
                    db,
                    worker_id=worker_id,
                    claim_limit=args.claim_limit,
                    lease_timeout_seconds=args.lease_timeout_seconds,
                    heartbeat_interval_seconds=args.heartbeat_interval_seconds,
                )
            finally:
                db.close()
            if args.once:
                return 0
            time.sleep(max(args.poll_interval_seconds, 0.1))
    except WorkerShutdown as stop:
        log_design_processing_event(logger, "worker_shutdown", worker_id=worker_id, reason=str(stop))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
