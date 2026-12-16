from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, Enum, ForeignKey, Index, String, Text, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .database import Base


class InquiryStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"
    NEEDS_REVIEW = "needs_review"
    RESOLVED = "resolved"


class Inquiry(Base):
    __tablename__ = "inquiries"
    __table_args__ = (
        UniqueConstraint("source", "external_id", name="uq_inquiries_source_external_id"),
        Index("ix_inquiries_status_created_id", "status", "created_at", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    external_id: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text)
    raw_payload: Mapped[dict[str, Any]] = mapped_column(JSONB(none_as_null=True))
    status: Mapped[InquiryStatus] = mapped_column(
        Enum(
            InquiryStatus,
            name="ck_inquiries_status",
            native_enum=False,
            create_constraint=True,
            values_callable=lambda enum_type: [member.value for member in enum_type],
        ),
        server_default=InquiryStatus.PENDING.value,
    )
    intent: Mapped[str | None] = mapped_column(Text)
    urgency: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[float | None]
    extracted_data: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    draft_reply: Mapped[str | None] = mapped_column(Text)
    crm_id: Mapped[str | None] = mapped_column(Text)
    retry_count: Mapped[int] = mapped_column(server_default=text("0"))
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    processing_token: Mapped[UUID | None] = mapped_column(unique=True, index=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    slack_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    urgency_delivery: Mapped[str | None] = mapped_column(Text)
    review_delivery: Mapped[str | None] = mapped_column(Text)
    review_retry_count: Mapped[int] = mapped_column(server_default=text("0"))
    review_next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class InquiryAction(Base):
    __tablename__ = "inquiry_actions"
    __table_args__ = (
        Index("ix_inquiry_actions_inquiry_id_id", "inquiry_id", "id"),
        CheckConstraint("previous_status IN ('needs_review', 'failed')"),
        CheckConstraint("(action = 'resolve' AND new_status = 'resolved') OR "
                        "(action = 'retry' AND new_status = 'pending')"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    inquiry_id: Mapped[int] = mapped_column(ForeignKey("inquiries.id"))
    action: Mapped[str] = mapped_column(Text)
    previous_status: Mapped[str] = mapped_column(Text)
    new_status: Mapped[str] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(String(500))
    previous_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.clock_timestamp())
