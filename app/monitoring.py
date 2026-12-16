"""Administrative PostgreSQL snapshot. No external requests or worker liveness inference."""

import logging

from fastapi import Response
from pydantic import BaseModel
from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.orm import Session

from .database import SessionLocal
from .events import log_event
from .init_db import MIGRATIONS, MigrationError, check_current_schema
from .models import Inquiry, InquiryStatus


class Metrics(BaseModel):
    status_counts: dict[InquiryStatus, int]
    pending_backlog: int
    ready_pending: int
    oldest_pending_age_seconds: int | None
    scheduled_retries: int
    scheduled_review_retries: int
    due_retries: int
    expired_processing_leases: int
    expired_review_leases: int
    failed_notifications: int
    uncertain_notifications: int


class Snapshot(BaseModel):
    schema_compatible: bool
    expected_schema_version: int
    metrics: Metrics | None


def _metrics(session: Session) -> Metrics:
    pending = Inquiry.status == InquiryStatus.PENDING
    processing = Inquiry.status == InquiryStatus.PROCESSING
    review = and_(
        Inquiry.status == InquiryStatus.NEEDS_REVIEW,
        Inquiry.review_delivery.in_(("scheduled", "sending")),
    )
    scheduled = and_(pending, Inquiry.next_retry_at.is_not(None))
    review_retry = and_(
        Inquiry.status == InquiryStatus.NEEDS_REVIEW,
        Inquiry.review_delivery == "scheduled", Inquiry.processing_token.is_(None),
        Inquiry.review_next_retry_at.is_not(None),
    )
    expired = or_(Inquiry.lease_expires_at.is_(None), Inquiry.lease_expires_at <= func.now())

    def count(condition):
        return func.count().filter(condition)

    # One aggregate scan. Each row can represent two distinct Slack outcomes.
    def notifications(*states: str):
        return count(Inquiry.urgency_delivery.in_(states)) + count(Inquiry.review_delivery.in_(states))

    row = session.execute(select(
        func.now().label("as_of"),
        func.min(Inquiry.created_at).filter(pending).label("oldest"),
        *(count(Inquiry.status == state).label(state.value) for state in InquiryStatus),
        count(and_(pending, or_(Inquiry.next_retry_at.is_(None), Inquiry.next_retry_at <= func.now()))).label("ready"),
        count(scheduled).label("ordinary"),
        count(review_retry).label("reviews"),
        count(or_(and_(scheduled, Inquiry.next_retry_at <= func.now()),
                  and_(review_retry, Inquiry.review_next_retry_at <= func.now()))).label("due"),
        count(and_(processing, expired)).label("expired_processing"),
        count(and_(review, Inquiry.processing_token.is_not(None), expired)).label("expired_review"),
        notifications("failed", "exhausted").label("notification_failures"),
        notifications("uncertain").label("uncertain"),
    )).mappings().one()
    oldest = row["oldest"]
    return Metrics(
        status_counts={state: row[state.value] for state in InquiryStatus},
        pending_backlog=row["pending"],
        ready_pending=row["ready"],
        oldest_pending_age_seconds=max(0, int((row["as_of"] - oldest).total_seconds())) if oldest else None,
        scheduled_retries=row["ordinary"] + row["reviews"],
        scheduled_review_retries=row["reviews"],
        due_retries=row["due"],
        expired_processing_leases=row["expired_processing"],
        expired_review_leases=row["expired_review"],
        failed_notifications=row["notification_failures"],
        uncertain_notifications=row["uncertain"],
    )


def monitoring(response: Response) -> Snapshot:
    """Read current database compatibility and queue metrics."""
    with SessionLocal() as session:
        session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        try:
            check_current_schema(session.connection())
        except MigrationError:
            log_event("schema_incompatible", level=logging.ERROR)
            response.status_code = 503
            return Snapshot(schema_compatible=False, expected_schema_version=len(MIGRATIONS), metrics=None)
        return Snapshot(schema_compatible=True, expected_schema_version=len(MIGRATIONS), metrics=_metrics(session))
