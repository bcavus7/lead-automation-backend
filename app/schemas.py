from pydantic import AwareDatetime, BaseModel, ConfigDict, JsonValue

from .models import InquiryStatus


class InquiryCreate(BaseModel):
    external_id: str
    source: str
    raw_payload: dict[str, JsonValue]


class InquiryRead(InquiryCreate):
    model_config = ConfigDict(from_attributes=True)

    id: int
    status: InquiryStatus
    intent: str | None
    urgency: str | None
    confidence: float | None
    extracted_data: dict[str, JsonValue] | None
    draft_reply: str | None
    crm_id: str | None
    retry_count: int
    next_retry_at: AwareDatetime | None
    last_error: str | None
    created_at: AwareDatetime
    updated_at: AwareDatetime
