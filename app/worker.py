import logging
import signal
from threading import Event

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from .database import SessionLocal
from .models import Inquiry, InquiryStatus
from .pipeline import process_inquiry


logger = logging.getLogger(__name__)


def claim_next_inquiry() -> tuple[int, dict] | None:
    with SessionLocal.begin() as session:
        inquiry = session.scalar(
            select(Inquiry)
            .where(Inquiry.status == InquiryStatus.PENDING)
            .order_by(Inquiry.created_at, Inquiry.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if inquiry is None:
            return None

        inquiry.status = InquiryStatus.PROCESSING
        return inquiry.id, inquiry.raw_payload


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    # HTTPX request URLs can contain contact emails and Slack webhook secrets.
    logging.getLogger("httpx").setLevel(logging.WARNING)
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

        inquiry_id, raw_payload = claim
        process_inquiry(inquiry_id, raw_payload)

    logger.info("Inquiry worker stopped")


if __name__ == "__main__":
    main()
