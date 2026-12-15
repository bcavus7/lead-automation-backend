import logging
from datetime import timedelta
from threading import Event, Thread

from pydantic import ValidationError
from sqlalchemy import func, update
from sqlalchemy.exc import SQLAlchemyError

from .ai_safety import prepare_input, validate_analysis
from .crm import CRMError, upsert_contact
from .database import SessionLocal
from .llm import InquiryAnalysisError, analyze_inquiry
from .models import Inquiry, InquiryStatus
from .schemas import InquiryAnalysis
from .slack import SlackError, send_notification


logger = logging.getLogger(__name__)
LEASE_DURATION = timedelta(minutes=5)
HEARTBEAT_SECONDS = 60
RETRY_DELAYS = (30, 60, 120)


class LostClaim(Exception):
    """The worker no longer owns a live processing lease."""


def _save_progress(inquiry: Inquiry, **fields) -> None:
    if inquiry.processing_token is None:
        raise LostClaim
    with SessionLocal.begin() as session:
        result = session.execute(
            update(Inquiry)
            .where(
                Inquiry.id == inquiry.id,
                Inquiry.status == InquiryStatus.PROCESSING,
                Inquiry.processing_token == inquiry.processing_token,
                Inquiry.lease_expires_at > func.clock_timestamp(),
            )
            .values(**fields)
        )
        if result.rowcount != 1:
            raise LostClaim


def _renew(inquiry: Inquiry) -> None:
    _save_progress(inquiry, lease_expires_at=func.clock_timestamp() + LEASE_DURATION)


def _heartbeat(inquiry: Inquiry, stop: Event) -> None:
    while not stop.wait(HEARTBEAT_SECONDS):
        try:
            _renew(inquiry)
        except LostClaim:
            return
        except SQLAlchemyError:
            logger.warning("Lease renewal failed for inquiry %s", inquiry.id)


def _finish(inquiry: Inquiry, status: InquiryStatus, reason: str | None = None) -> None:
    _save_progress(
        inquiry,
        status=status,
        processing_token=None,
        lease_expires_at=None,
        next_retry_at=None,
        last_error=reason,
    )
    logger.info("Inquiry %s finished with status %s", inquiry.id, status)


def _saved_analysis(inquiry: Inquiry) -> InquiryAnalysis | None:
    try:
        return InquiryAnalysis.model_validate(inquiry, from_attributes=True)
    except ValidationError:
        return None


def _notify(inquiry: Inquiry, analysis: InquiryAnalysis | None, reason: str) -> None:
    if inquiry.slack_notified_at is not None:
        return
    _renew(inquiry)
    send_notification(
        f"Inquiry ID: {inquiry.id}\n"
        f"Intent: {analysis.intent if analysis else 'unknown'}\n"
        f"Urgency: {analysis.urgency if analysis else 'unknown'}\n"
        f"Confidence: {analysis.confidence if analysis else 'unknown'}\n"
        f"Reason: {reason}"
    )
    _save_progress(inquiry, slack_notified_at=func.clock_timestamp())


def _review(inquiry: Inquiry, analysis: InquiryAnalysis | None, reason: str) -> None:
    try:
        _notify(inquiry, analysis, reason)
    except SlackError:
        # A failed review alert must not restart the processing cycle.
        logger.warning("Review notification failed for inquiry %s", inquiry.id)
        reason += " Review notification failed."
    _finish(inquiry, InquiryStatus.NEEDS_REVIEW, reason)


def _handle_failure(
    inquiry: Inquiry,
    analysis: InquiryAnalysis | None,
    reason: str,
    *,
    retryable: bool,
    slack_failed: bool = False,
) -> None:
    if retryable and inquiry.retry_count < len(RETRY_DELAYS):
        delay = RETRY_DELAYS[inquiry.retry_count]
        _save_progress(
            inquiry,
            status=InquiryStatus.PENDING,
            retry_count=inquiry.retry_count + 1,
            next_retry_at=func.clock_timestamp() + timedelta(seconds=delay),
            last_error=reason,
            processing_token=None,
            lease_expires_at=None,
        )
        logger.warning("Inquiry %s scheduled for retry in %s seconds", inquiry.id, delay)
        return

    if retryable:
        reason += " Retry limit reached."
    if slack_failed:
        _finish(inquiry, InquiryStatus.NEEDS_REVIEW, reason)
    else:
        _review(inquiry, analysis, reason)


def _run(inquiry: Inquiry, abandoned: bool) -> None:
    analysis = _saved_analysis(inquiry)
    if abandoned:
        _handle_failure(inquiry, analysis, "Processing lease expired.", retryable=True)
        return

    try:
        if analysis is None:
            _renew(inquiry)
            analysis = analyze_inquiry(inquiry.raw_payload)
            _save_progress(inquiry, **analysis.model_dump())
        else:
            # Legacy checkpoints passed schema validation before the safety checks existed.
            fields, _ = prepare_input(inquiry.raw_payload)
            validate_analysis(analysis, fields)

        if analysis.confidence < 0.7 or analysis.intent == "unknown":
            reason = "Low confidence" if analysis.confidence < 0.7 else "Unknown intent"
            _notify(inquiry, analysis, reason)
            _finish(inquiry, InquiryStatus.NEEDS_REVIEW, reason)
            return

        if analysis.intent != "spam":
            contact = analysis.extracted_data
            if not inquiry.crm_id and contact.email and contact.email.strip():
                _renew(inquiry)
                crm_id = upsert_contact(contact, check_ownership=lambda: _renew(inquiry))
                _save_progress(inquiry, crm_id=crm_id)
            if analysis.urgency == "high":
                _notify(inquiry, analysis, "High urgency")

        _finish(inquiry, InquiryStatus.COMPLETED)
    except InquiryAnalysisError as error:
        reason = f"Inquiry analysis failed ({error.category.value})."
        _handle_failure(inquiry, None, reason, retryable=error.retryable)
    except CRMError as error:
        _handle_failure(inquiry, analysis, "CRM sync failed.", retryable=error.retryable)
    except SlackError as error:
        _handle_failure(
            inquiry,
            analysis,
            "Slack notification failed.",
            retryable=error.retryable,
            slack_failed=True,
        )


def process_inquiry(inquiry: Inquiry, *, abandoned: bool = False) -> None:
    """Run a committed worker claim without keeping a database session open."""
    stop = Event()
    heartbeat = Thread(target=_heartbeat, args=(inquiry, stop), daemon=True)
    heartbeat.start()
    try:
        _run(inquiry, abandoned)
    except LostClaim:
        logger.warning("Lost ownership of inquiry %s", inquiry.id)
    except Exception:
        # Exception text can include credentials, SQL parameters, or customer data.
        logger.error("Internal processing failure for inquiry %s", inquiry.id)
        try:
            _finish(inquiry, InquiryStatus.FAILED, "Internal processing failure.")
        except (SQLAlchemyError, LostClaim):
            logger.error("Could not record failure for inquiry %s", inquiry.id)
    finally:
        stop.set()
        heartbeat.join()
