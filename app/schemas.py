from typing import Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, model_validator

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


class ExtractedData(BaseModel):
    name: str | None
    email: str | None
    phone: str | None
    company: str | None
    job_title: str | None


class InquiryAnalysis(BaseModel):
    intent: Literal["sales", "support", "billing", "general", "spam", "unknown"]
    urgency: Literal["low", "medium", "high"]
    confidence: float = Field(ge=0, le=1, strict=True)
    extracted_data: ExtractedData
    draft_reply: str

    @model_validator(mode="after")
    def validate_spam_reply(self) -> Self:
        if self.intent == "spam" and self.draft_reply != "":
            raise ValueError("Spam inquiries require an empty draft reply.")
        return self
