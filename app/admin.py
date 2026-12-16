"""Shared-key review API. Only the ordinary worker performs external delivery."""

import logging
import re
from typing import Annotated, Generic, Literal, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from .ai_safety import AnalysisFailure
from .config import get_settings
from .database import SessionLocal
from .models import Inquiry, InquiryAction, InquiryStatus
from .schemas import InquiryAnalysis, InquiryRead
from .webhook import ProtectedRoute


logger = logging.getLogger(__name__)
REVIEW = (InquiryStatus.NEEDS_REVIEW, InquiryStatus.FAILED)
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
KNOWN_ERRORS = (
    {"Low confidence", "Unknown intent", "Internal processing failure."}
    | with_alerts({*ANALYSIS_ERRORS.values(), LEASE, LEASE + EXHAUSTED})
    | RETRYABLE
)


def safe_error(error: str | None) -> str | None:
    if error is None or error in KNOWN_ERRORS:
        return error
    return "Unrecognized failure."


class AdminRoute(ProtectedRoute):
    admin = True

    def get_route_handler(self):
        protected = super().get_route_handler()

        async def handle(request: Request):
            try:
                response = await protected(request)
            except HTTPException as exc:
                response = JSONResponse({"detail": exc.detail}, exc.status_code, headers=exc.headers)
            except SQLAlchemyError:
                logger.error("Administrative database operation failed")
                response = JSONResponse({"detail": "Database unavailable"}, 503)
            except Exception:
                logger.error("Administrative request failed")
                response = JSONResponse({"detail": "Administrative request failed"}, 500)
            response.headers["Cache-Control"] = "no-store"
            return response

        return handle


router = APIRouter(
    prefix="/admin/inquiries",
    route_class=AdminRoute,
    dependencies=[Depends(APIKeyHeader(name="X-Admin-API-Key", scheme_name="AdminAPIKey"))],
    responses={401: {"description": "Unauthorized"}, 503: {"description": "Admin access or database unavailable"}},
)
InquiryId = Annotated[int, Path(ge=1, le=2147483647)]
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0, le=2147483647)]
Action = Literal["resolve", "retry"]


class Reason(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    reason: str = Field(min_length=1, max_length=500)

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        if not value.strip() or not value.isprintable() or sensitive(value, credentials()):
            raise ValueError("Invalid reason")
        return value.strip()


class Summary(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    status: InquiryStatus
    last_error: str | None
    retry_count: int
    created_at: AwareDatetime
    updated_at: AwareDatetime


class Detail(InquiryRead):
    slack_notified_at: AwareDatetime | None
    lease_expires_at: AwareDatetime | None


class ActionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    inquiry_id: int
    action: Action
    previous_status: InquiryStatus
    new_status: InquiryStatus
    reason: str
    previous_error: str | None
    created_at: AwareDatetime


T = TypeVar("T")


class Page(BaseModel, Generic[T]):
    items: list[T]
    limit: int
    offset: int
    has_more: bool


def credentials() -> tuple[str, ...]:
    settings = get_settings()
    secrets = (
        settings.admin_api_key, settings.webhook_api_key, settings.openai_api_key,
        settings.hubspot_access_token, settings.slack_webhook_url, settings.database_url,
    )
    # SQLAlchemy has already decoded any escaped characters in the password.
    password = settings.database().password
    values = tuple(key.get_secret_value() for key in secrets if key.get_secret_value())
    return values + (password,) if password else values


_CREDENTIAL = re.compile(r"password|passwd|passcode|secret|token|authorization|apikey|cookie|privatekey|webhookurl")
_INLINE_SECRET = re.compile(
    r"\bbearer\s+\S+|-----BEGIN [A-Z ]*PRIVATE KEY|://[^\s/]+:[^\s/]+@"
    r"|\b(?:password|passwd|secret|token|api[ _-]?key|authorization|cookie)\s*(?:[:=]|\bis\b)"
    r"|\b(?:sk-|xox[baprs]-|gh[pousr]_|github_pat_|AKIA)[\w-]{6,}|https://hooks\.slack(?:-gov)?\.com/",
    re.I,
)


def sensitive(value: str, secrets: tuple[str, ...]) -> bool:
    return bool(_INLINE_SECRET.search(value)) or any(secret in value for secret in secrets)


def redact(value, secrets: tuple[str, ...]):
    """Keep the stored JSON unchanged. Mask recognizable credentials in the inspection copy."""
    if isinstance(value, dict):
        return {
            redact(key, secrets): "[redacted]" if _CREDENTIAL.search(re.sub("[^a-z]", "", key.lower()))
            else redact(item, secrets)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact(item, secrets) for item in value]
    if isinstance(value, str) and sensitive(value, secrets):
        return "[redacted]"
    return value


@router.get("")
def queue(status: InquiryStatus | None = None, limit: Limit = 25, offset: Offset = 0) -> Page[Summary]:
    statement = (
        select(Inquiry.id, Inquiry.status, Inquiry.last_error, Inquiry.retry_count,
               Inquiry.created_at, Inquiry.updated_at)
        .where(Inquiry.status == status if status else Inquiry.status.in_(REVIEW))
        .order_by(Inquiry.created_at, Inquiry.id).offset(offset).limit(limit + 1)
    )
    with SessionLocal() as session:
        rows = session.execute(statement).all()
        items = [Summary.model_validate(row) for row in rows[:limit]]
        for item in items:
            item.last_error = safe_error(item.last_error)
        return Page(items=items, limit=limit, offset=offset, has_more=len(rows) > limit)


@router.get("/{id}")
def inspect_inquiry(id: InquiryId) -> Detail:
    with SessionLocal() as session:
        inquiry = session.get(Inquiry, id)
        if inquiry is None:
            raise HTTPException(404, "Inquiry not found")
        data = Detail.model_validate(inquiry).model_dump()
        data["last_error"] = safe_error(inquiry.last_error)
        secrets = credentials()
        for key in ("source", "external_id", "raw_payload", "extracted_data", "draft_reply", "crm_id",
                    "intent", "urgency"):
            data[key] = redact(data[key], secrets)
        return Detail.model_validate(data)


@router.get("/{id}/actions")
def history(id: InquiryId, limit: Limit = 25, offset: Offset = 0) -> Page[ActionRead]:
    with SessionLocal() as session:
        if session.scalar(select(Inquiry.id).where(Inquiry.id == id)) is None:
            raise HTTPException(404, "Inquiry not found")
        rows = session.scalars(
            select(InquiryAction).where(InquiryAction.inquiry_id == id)
            .order_by(InquiryAction.id.desc()).offset(offset).limit(limit + 1)
        ).all()
        items = [ActionRead.model_validate(row) for row in rows[:limit]]
        # Credentials may have rotated since these reasons were recorded.
        secrets = credentials()
        for item in items:
            item.reason = redact(item.reason, secrets)
        return Page(items=items, limit=limit, offset=offset, has_more=len(rows) > limit)


def schedule_retry(inquiry: Inquiry) -> None:
    reason = inquiry.last_error
    reanalyze = reason in REANALYZE
    if (
        (not reanalyze and reason not in RETRYABLE)
        or inquiry.intent == "unknown"
        or (inquiry.confidence is not None and inquiry.confidence < 0.7)
        or (reanalyze and inquiry.crm_id is not None)
    ):
        raise HTTPException(409, "Inquiry is not eligible for retry")

    if inquiry.crm_id is not None:
        # The worker would implicitly reanalyze a missing or malformed checkpoint.
        try:
            InquiryAnalysis.model_validate(inquiry, from_attributes=True)
        except ValidationError:
            raise HTTPException(409, "Retry would require reanalysis after CRM delivery") from None
    if reanalyze:
        inquiry.intent = inquiry.urgency = inquiry.confidence = None
        inquiry.extracted_data = inquiry.draft_reply = None
    inquiry.status = InquiryStatus.PENDING
    inquiry.retry_count = 0
    inquiry.next_retry_at = None
    inquiry.processing_token = None
    inquiry.lease_expires_at = None
    inquiry.last_error = None


def apply_action(id: int, action: Action, body: Reason) -> ActionRead:
    with SessionLocal.begin() as session:
        inquiry = session.get(Inquiry, id, with_for_update=True)
        if inquiry is None:
            raise HTTPException(404, "Inquiry not found")
        if inquiry.status not in REVIEW:
            raise HTTPException(409, "Inquiry is not awaiting review")

        previous_status = inquiry.status
        previous_error = safe_error(inquiry.last_error)
        if action == "retry":
            schedule_retry(inquiry)
        else:
            inquiry.status = InquiryStatus.RESOLVED

        entry = InquiryAction(
            inquiry_id=id, action=action, previous_status=previous_status,
            new_status=inquiry.status, reason=body.reason, previous_error=previous_error,
        )
        session.add(entry)
        session.flush()
        return ActionRead.model_validate(entry)


@router.post("/{id}/resolve", responses={409: {"description": "Invalid transition"}})
def resolve(id: InquiryId, body: Reason) -> ActionRead:
    return apply_action(id, "resolve", body)


@router.post("/{id}/retry", responses={409: {"description": "Ineligible retry"}})
def retry(id: InquiryId, body: Reason) -> ActionRead:
    return apply_action(id, "retry", body)
