import logging
from datetime import timedelta
from threading import Event, Thread

from pydantic import ValidationError
from sqlalchemy import func, update
from sqlalchemy.exc import SQLAlchemyError

from .ai_safety import prepare_input, validate_analysis
from .config import get_settings
from .crm import CRMError, upsert_contact
from .database import SessionLocal
from .events import log_event
from .failures import (
    ALERT_FAILED, ANALYSIS_ERRORS, CRM, DECISIONS, EXHAUSTED, LEASE, SLACK, UNCERTAIN, safe_error,
)
from .llm import InquiryAnalysisError, analyze_inquiry
from .models import Inquiry, InquiryStatus
from .rules import evaluate
from .schemas import InquiryAnalysis
from .slack import SlackError, send_notification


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
            log_event("lease_renewal_failed", inquiry.id, level=logging.WARNING, database_error=True)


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
    count = fields.get("review_retry_count", fields.get("retry_count"))
    if count is not None:
        review = fields.get("review_delivery") == "scheduled"
        log_event("review_retry_scheduled" if review else "retry_scheduled", inquiry.id,
                  level=logging.WARNING, status=status, reason=reason, retry_count=count,
                  delay_seconds=RETRY_DELAYS[count - 1])
    else:
        log_event("processing_finished", inquiry.id, status=status, reason=reason,
                  level=logging.WARNING if reason else logging.INFO)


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
        log_event("review_delivery_uncertain" if error.uncertain else "review_delivery_failed",
                  inquiry.id, level=logging.WARNING)
        _review_failure(inquiry, reason, error)
        return
    _finish(inquiry, InquiryStatus.NEEDS_REVIEW, reason, review_delivery="sent",
            slack_notified_at=func.clock_timestamp())
    log_event("review_checkpoint_saved", inquiry.id)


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
        return

    if reason == SLACK:
        _finish(inquiry, InquiryStatus.NEEDS_REVIEW, SLACK + (EXHAUSTED if retryable else ""),
                urgency_delivery="exhausted" if retryable else "failed")
    else:
        _review(inquiry, analysis, reason + (EXHAUSTED if retryable else ""))


def _run(inquiry: Inquiry, abandoned: bool) -> None:
    # Terminal alert retries and in-flight sends never restart ordinary processing.
    if inquiry.review_delivery == "sending" or (
        inquiry.review_delivery == "scheduled" and (inquiry.status == InquiryStatus.NEEDS_REVIEW or abandoned)
    ):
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
            log_event("analysis_saved", inquiry.id)
        else:
            # Legacy checkpoints passed schema validation before the safety checks existed.
            fields, _ = prepare_input(inquiry.raw_payload)
            validate_analysis(analysis, fields)

        decision = evaluate(analysis, get_settings().business)
        # A scheduled POST was definitively not delivered. Retire it if policy changed.
        if inquiry.urgency_delivery == "scheduled" and not decision.urgency_reason:
            _save_progress(inquiry, urgency_delivery="cancelled")
        if decision.review_reason:
            _review(inquiry, analysis, decision.review_reason)
            return
        if inquiry.review_delivery == "scheduled":
            _save_progress(inquiry, review_delivery="cancelled")

        if decision.sync_crm and not inquiry.crm_id:
            contact = analysis.extracted_data
            _renew(inquiry)
            crm_id = upsert_contact(contact, check_ownership=lambda: _renew(inquiry))
            try:
                _save_progress(inquiry, crm_id=crm_id)
                log_event("crm_checkpoint_saved", inquiry.id)
            except SQLAlchemyError:
                log_event("crm_checkpoint_failed", inquiry.id, level=logging.ERROR, database_error=True)
                # The next claim reads the checkpoint or reconciles by email.
                raise CRMError("Contact checkpoint unavailable.", retryable=True) from None

        if decision.urgency_reason and inquiry.urgency_delivery != "sent" and not _legacy_alert(inquiry):
            _send(inquiry, analysis, decision.urgency_reason, review=False)
            _save_progress(inquiry, urgency_delivery="sent", slack_notified_at=func.clock_timestamp())
            log_event("urgency_checkpoint_saved", inquiry.id)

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
        log_event("claim_lost", inquiry.id, level=logging.WARNING)
    except SQLAlchemyError:
        # A commit may have succeeded. Let lease recovery inspect durable markers.
        log_event("checkpoint_failed", inquiry.id, level=logging.ERROR, database_error=True)
    except Exception:
        # Exception text can include credentials, SQL parameters, or customer data.
        log_event("processing_failed", inquiry.id, level=logging.ERROR)
        try:
            _finish(inquiry, InquiryStatus.FAILED, "Internal processing failure.")
        except (SQLAlchemyError, LostClaim):
            log_event("failure_record_failed", inquiry.id, level=logging.ERROR)
    finally:
        stop.set()
        heartbeat.join()
