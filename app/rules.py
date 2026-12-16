"""Business decisions for safety-validated analysis. Delivery state belongs to the pipeline."""

from dataclasses import dataclass

from .ai_safety import usable_email
from .config import URGENCIES, BusinessSettings
from .schemas import InquiryAnalysis


@dataclass(frozen=True, slots=True)
class Decision:
    review_reason: str | None = None
    sync_crm: bool = False
    urgency_reason: str | None = None


def review_reason(intent: str | None, confidence: float | None, policy: BusinessSettings) -> str | None:
    if confidence is not None and confidence < policy.min_ai_confidence:
        return "Low confidence"
    if intent == "unknown":
        return "Unknown intent"
    if intent in policy.review_intents:
        return "Intent requires review"
    return None


def evaluate(analysis: InquiryAnalysis, policy: BusinessSettings) -> Decision:
    reason = review_reason(analysis.intent, analysis.confidence, policy)
    if reason:
        return Decision(review_reason=reason)
    if analysis.intent == "spam":
        return Decision()

    threshold = policy.notification_min_urgency
    notify = threshold != "off" and URGENCIES.index(analysis.urgency) >= URGENCIES.index(threshold)
    return Decision(
        sync_crm=(
            policy.crm_enabled and analysis.intent in policy.crm_intents
            and usable_email(analysis.extracted_data.email)
        ),
        urgency_reason=f"{analysis.urgency.capitalize()} urgency" if notify else None,
    )
