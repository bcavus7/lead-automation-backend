import logging
from datetime import timedelta
from threading import Event, Thread

from pydantic import ValidationError
from sqlalchemy import func, update
from sqlalchemy.exc import SQLAlchemyError

from .ai_safety import prepare_input, validate_analysis
from .crm import CRMError, upsert_contact
from .database import SessionLocal
from .failures import (
    ALERT_FAILED, ANALYSIS_ERRORS, CRM, DECISIONS, EXHAUSTED, LEASE, SLACK, UNCERTAIN, safe_error,
)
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
    if inquiry.processing_token is None or inquiry.status not in (
        InquiryStatus.PROCESSING, InquiryStatus.NEEDS_REVIEW
    ):
        raise LostClaim
    with SessionLocal.begin() as session:
        result = session.execute(
            update(Inquiry)
            .where(
                Inquiry.id == inquiry.id,
                Inquiry.status == inquiry.status,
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


def _finish(inquiry: Inquiry, status: InquiryStatus, reason: str | None = None, **fields) -> None:
    fields.setdefault("next_retry_at", None)
    fields.setdefault("review_next_retry_at", None)
    _save_progress(
        inquiry,
        status=status,
        processing_token=None,
        lease_expires_at=None,
        last_error=reason,
        **fields,
    )
    logger.info("Inquiry %s moved to %s", inquiry.id, status)


def _saved_analysis(inquiry: Inquiry) -> InquiryAnalysis | None:
    try:
        return InquiryAnalysis.model_validate(inquiry, from_attributes=True)
    except ValidationError:
        return None


def _legacy_alert(inquiry: Inquiry) -> bool:
    # A pre-P6 timestamp alone cannot tell us which alert was delivered.
    return (inquiry.slack_notified_at is not None and inquiry.review_delivery is None
            and inquiry.urgency_delivery is None)


def _send(inquiry: Inquiry, analysis: InquiryAnalysis | None, reason: str, *, review: bool) -> None:
    # Commit intent before POST. A crash from here until acknowledgment is ambiguous.
    marker = {"review_delivery": "sending", "last_error": reason} if review else {"urgency_delivery": "sending"}
    _save_progress(inquiry, lease_expires_at=func.clock_timestamp() + LEASE_DURATION, **marker)
    try:
        send_notification(
            f"Inquiry ID: {inquiry.id}\n"
            f"Intent: {analysis.intent if analysis else 'unknown'}\n"
            f"Urgency: {analysis.urgency if analysis else 'unknown'}\n"
            f"Confidence: {analysis.confidence if analysis else 'unknown'}\n"
            f"Reason: {reason}"
        )
    except (SlackError, LostClaim):
        raise
    except Exception:
        raise SlackError(UNCERTAIN, uncertain=True) from None


def _review_failure(inquiry: Inquiry, reason: str, error: SlackError) -> None:
    # Business-rule alerts retain their original pending/backoff contract. Terminal
    # failure alerts have a separate budget and never leave the review queue.
    decision = reason in DECISIONS
    count = inquiry.retry_count if decision else inquiry.review_retry_count
    if error.uncertain:
        state = "uncertain"
    elif not error.retryable:
        state = "failed"
    elif count >= len(RETRY_DELAYS):
        state = "exhausted"
        if decision:
            reason += EXHAUSTED
    else:
        due = func.clock_timestamp() + timedelta(seconds=RETRY_DELAYS[count])
        if decision:
            _finish(inquiry, InquiryStatus.PENDING, reason, review_delivery="scheduled",
                    retry_count=count + 1, next_retry_at=due)
        else:
            _finish(inquiry, InquiryStatus.NEEDS_REVIEW, reason + ALERT_FAILED,
                    review_delivery="scheduled", review_retry_count=count + 1, review_next_retry_at=due)
        return
    _finish(inquiry, InquiryStatus.NEEDS_REVIEW, reason + ALERT_FAILED, review_delivery=state)


def _review(inquiry: Inquiry, analysis: InquiryAnalysis | None, reason: str) -> None:
    if _legacy_alert(inquiry) or inquiry.review_delivery in {"sent", "uncertain"}:
        _finish(inquiry, InquiryStatus.NEEDS_REVIEW, reason)
        return
    try:
        _send(inquiry, analysis, reason, review=True)
    except SlackError as error:
        logger.warning("Review notification unsuccessful for inquiry %s", inquiry.id)
        _review_failure(inquiry, reason, error)
        return
    _finish(inquiry, InquiryStatus.NEEDS_REVIEW, reason, review_delivery="sent",
            slack_notified_at=func.clock_timestamp())


def _resume_review(inquiry: Inquiry, abandoned: bool) -> None:
    # Never send arbitrary stored error text or restart analysis/CRM on this path.
    reason = (safe_error(inquiry.last_error) or "Unrecognized failure.").removesuffix(ALERT_FAILED)
    if inquiry.review_delivery == "sending":
        _review_failure(inquiry, reason, SlackError(UNCERTAIN, uncertain=True))
    elif abandoned:
        _review_failure(inquiry, reason, SlackError("Review claim expired.", retryable=True))
    else:
        analysis = None if reason.startswith("Inquiry analysis failed (") else _saved_analysis(inquiry)
        _review(inquiry, analysis, reason)


def _handle_failure(
    inquiry: Inquiry, analysis: InquiryAnalysis | None, reason: str, *, retryable: bool,
) -> None:
    if retryable and inquiry.retry_count < len(RETRY_DELAYS):
        delay = RETRY_DELAYS[inquiry.retry_count]
        fields = {"urgency_delivery": "scheduled"} if reason == SLACK else {}
        _finish(inquiry, InquiryStatus.PENDING, reason, retry_count=inquiry.retry_count + 1,
                next_retry_at=func.clock_timestamp() + timedelta(seconds=delay), **fields)
        logger.warning("Inquiry %s scheduled for retry in %s seconds", inquiry.id, delay)
        return

    if reason == SLACK:
        _finish(inquiry, InquiryStatus.NEEDS_REVIEW, SLACK + (EXHAUSTED if retryable else ""),
                urgency_delivery="exhausted" if retryable else "failed")
    else:
        _review(inquiry, analysis, reason + (EXHAUSTED if retryable else ""))


def _run(inquiry: Inquiry, abandoned: bool) -> None:
    if inquiry.review_delivery in {"scheduled", "sending"}:
        _resume_review(inquiry, abandoned)
        return
    if inquiry.urgency_delivery in {"sending", "uncertain"}:
        _finish(inquiry, InquiryStatus.NEEDS_REVIEW, UNCERTAIN, urgency_delivery="uncertain")
        return
    analysis = _saved_analysis(inquiry)
    if abandoned:
        _handle_failure(inquiry, analysis, LEASE, retryable=True)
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
            _review(inquiry, analysis, reason)
            return

        if analysis.intent != "spam":
            contact = analysis.extracted_data
            if not inquiry.crm_id and contact.email and contact.email.strip():
                _renew(inquiry)
                crm_id = upsert_contact(contact, check_ownership=lambda: _renew(inquiry))
                try:
                    _save_progress(inquiry, crm_id=crm_id)
                except SQLAlchemyError:
                    # The next claim reads the checkpoint or reconciles by email.
                    raise CRMError("Contact checkpoint unavailable.", retryable=True) from None
            if analysis.urgency == "high" and inquiry.urgency_delivery != "sent" and not _legacy_alert(inquiry):
                _send(inquiry, analysis, "High urgency", review=False)
                _save_progress(inquiry, urgency_delivery="sent", slack_notified_at=func.clock_timestamp())

        _finish(inquiry, InquiryStatus.COMPLETED)
    except InquiryAnalysisError as error:
        _handle_failure(inquiry, None, ANALYSIS_ERRORS[error.category], retryable=error.retryable)
    except CRMError as error:
        _handle_failure(inquiry, analysis, CRM, retryable=error.retryable)
    except SlackError as error:
        if error.uncertain:
            _finish(inquiry, InquiryStatus.NEEDS_REVIEW, UNCERTAIN, urgency_delivery="uncertain")
        else:
            _handle_failure(inquiry, analysis, SLACK, retryable=error.retryable)


def process_inquiry(inquiry: Inquiry, *, abandoned: bool = False) -> None:
    """Run a committed worker claim without keeping a database session open."""
    stop = Event()
    heartbeat = Thread(target=_heartbeat, args=(inquiry, stop), daemon=True)
    heartbeat.start()
    try:
        _run(inquiry, abandoned)
    except LostClaim:
        logger.warning("Lost ownership of inquiry %s", inquiry.id)
    except SQLAlchemyError:
        # A commit may have succeeded. Let lease recovery inspect durable markers.
        logger.error("Database checkpoint unavailable for inquiry %s", inquiry.id)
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
