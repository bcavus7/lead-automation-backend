import logging
import signal
from threading import Event
from uuid import uuid4

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import SQLAlchemyError

from .config import get_settings
from .database import SessionLocal
from .models import Inquiry, InquiryStatus
from .pipeline import LEASE_DURATION, process_inquiry


logger = logging.getLogger(__name__)


def claim_next_inquiry() -> tuple[Inquiry, bool] | None:
    """Claim due work or take ownership of an abandoned attempt for recovery."""
    due = and_(
        Inquiry.status == InquiryStatus.PENDING,
        or_(Inquiry.next_retry_at.is_(None), Inquiry.next_retry_at <= func.now()),
    )
    # Rows left processing before the lease upgrade have no expiry.
    expired = and_(
        Inquiry.status == InquiryStatus.PROCESSING,
        or_(Inquiry.lease_expires_at.is_(None), Inquiry.lease_expires_at <= func.now()),
    )
    # Keep these rows visible to reviewers while the worker owns only the alert.
    review = and_(
        Inquiry.status == InquiryStatus.NEEDS_REVIEW,
        Inquiry.review_delivery.in_(("scheduled", "sending")),
        Inquiry.review_next_retry_at <= func.now(),
        or_(Inquiry.lease_expires_at.is_(None), Inquiry.lease_expires_at <= func.now()),
    )
    with SessionLocal.begin() as session:
        row = session.execute(
            select(Inquiry, func.clock_timestamp())
            .where(or_(due, expired, review))
            .order_by(Inquiry.created_at, Inquiry.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        ).one_or_none()
        if row is None:
            return None

        inquiry, now = row
        abandoned = inquiry.status == InquiryStatus.PROCESSING or (
            inquiry.status == InquiryStatus.NEEDS_REVIEW and inquiry.processing_token is not None
        )
        if inquiry.status != InquiryStatus.NEEDS_REVIEW:
            inquiry.status = InquiryStatus.PROCESSING
        inquiry.processing_token = uuid4()
        inquiry.lease_expires_at = now + LEASE_DURATION
        inquiry.next_retry_at = None
        session.flush()
        session.expunge(inquiry)
        return inquiry, abandoned


def main() -> None:
    get_settings().validate_worker()
    logging.basicConfig(level=logging.INFO)
    stop = Event()
    signal.signal(signal.SIGINT, lambda signum, frame: stop.set())
    logger.info("Inquiry worker started")
    while not stop.is_set():
        try:
            claim = claim_next_inquiry()
        except SQLAlchemyError:
            logger.error("Could not claim an inquiry from PostgreSQL")
            stop.wait(5)
            continue

        if claim is None:
            stop.wait(5)
            continue

        inquiry, abandoned = claim
        process_inquiry(inquiry, abandoned=abandoned)

    logger.info("Inquiry worker stopped")


if __name__ == "__main__":
    main()
