"""Controlled worker messages shared with review recovery and the admin API."""

from .ai_safety import AnalysisFailure


EXHAUSTED = " Retry limit reached."
ALERT_FAILED = " Review notification failed."
ANALYSIS_ERRORS = {category: f"Inquiry analysis failed ({category.value})." for category in AnalysisFailure}
REANALYSIS_ERRORS = {
    ANALYSIS_ERRORS[AnalysisFailure.INVALID_RESPONSE],
    ANALYSIS_ERRORS[AnalysisFailure.UNSAFE_DRAFT],
    ANALYSIS_ERRORS[AnalysisFailure.UNVERIFIED_CONTACT],
}
PROVIDER = ANALYSIS_ERRORS[AnalysisFailure.PROVIDER_FAILURE]
CRM = "CRM sync failed."
SLACK = "Slack notification failed."


def with_alerts(reasons: set[str]) -> set[str]:
    return reasons | {reason + ALERT_FAILED for reason in reasons}


# Match entire worker messages. A permanent provider failure is ineligible.
REANALYZE = with_alerts(REANALYSIS_ERRORS)
# A failed Slack delivery never triggers another review alert.
RETRYABLE = with_alerts({CRM, CRM + EXHAUSTED, PROVIDER + EXHAUSTED}) | {SLACK, SLACK + EXHAUSTED}
LEASE = "Processing lease expired."
UNCERTAIN = "Slack delivery uncertain."
DECISIONS = {"Low confidence", "Unknown intent", "Intent requires review"}
KNOWN_ERRORS = (
    {UNCERTAIN, "Internal processing failure."}
    | with_alerts(DECISIONS | {reason + EXHAUSTED for reason in DECISIONS})
    | with_alerts({*ANALYSIS_ERRORS.values(), LEASE, LEASE + EXHAUSTED})
    | RETRYABLE
)


def safe_error(error: str | None) -> str | None:
    if error is None or error in KNOWN_ERRORS:
        return error
    return "Unrecognized failure."
