import logging

from sqlalchemy import update
from sqlalchemy.exc import SQLAlchemyError

from .crm import upsert_contact
from .database import SessionLocal
from .llm import analyze_inquiry
from .models import Inquiry, InquiryStatus
from .slack import send_notification


logger = logging.getLogger(__name__)


def _save_progress(inquiry_id: int, **fields) -> None:
    with SessionLocal.begin() as session:
        result = session.execute(
            update(Inquiry)
            .where(Inquiry.id == inquiry_id, Inquiry.status == InquiryStatus.PROCESSING)
            .values(**fields)
        )
        if result.rowcount != 1:
            raise RuntimeError("Inquiry is no longer processing.")


def process_inquiry(inquiry_id: int, raw_payload: dict) -> None:
    """Process a committed worker claim, preserving each completed stage."""
    stage = "Inquiry analysis"
    try:
        analysis = analyze_inquiry(raw_payload)
        stage = "Saving analysis"
        _save_progress(inquiry_id, **analysis.model_dump())

        final_status = InquiryStatus.COMPLETED
        reason = None
        if analysis.confidence < 0.7 or analysis.intent == "unknown":
            final_status = InquiryStatus.NEEDS_REVIEW
            reason = "Low confidence" if analysis.confidence < 0.7 else "Unknown intent"
        elif analysis.intent != "spam":
            contact = analysis.extracted_data
            if contact.email and contact.email.strip():
                stage = "CRM sync"
                crm_id = upsert_contact(contact)
                stage = "Saving CRM ID"
                _save_progress(inquiry_id, crm_id=crm_id)
            if analysis.urgency == "high":
                reason = "High urgency"

        if reason:
            stage = "Slack notification"
            send_notification(
                f"Inquiry ID: {inquiry_id}\n"
                f"Intent: {analysis.intent}\n"
                f"Urgency: {analysis.urgency}\n"
                f"Confidence: {analysis.confidence}\n"
                f"Reason: {reason}"
            )

        stage = "Saving final status"
        _save_progress(inquiry_id, status=final_status)
        logger.info("Inquiry %s finished with status %s", inquiry_id, final_status)
    except Exception:
        # Integration and database exception text may contain credentials or customer data.
        logger.error("Inquiry %s failed during %s", inquiry_id, stage)
        try:
            _save_progress(inquiry_id, status=InquiryStatus.FAILED, last_error=f"{stage} failed.")
        except (SQLAlchemyError, RuntimeError):
            logger.error("Could not record failure for inquiry %s", inquiry_id)
