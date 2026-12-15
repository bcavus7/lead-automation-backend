from typing import Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

from .models import InquiryStatus


class InquiryCreate(BaseModel):
    external_id: str = Field(min_length=1, max_length=255)
    source: str = Field(min_length=1, max_length=100)
    raw_payload: dict[str, JsonValue]

    @field_validator("external_id", "source")
    @classmethod
    def nonblank_identifier(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Identifier must not be blank.")
        return value


class InquiryRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    # Stored identifiers can predate the webhook's intake restrictions.
    external_id: str
    source: str
    raw_payload: dict[str, JsonValue]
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
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    name: str | None
    email: str | None
    phone: str | None
    company: str | None
    job_title: str | None


class InquiryAnalysis(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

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
