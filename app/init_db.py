from sqlalchemy import Connection, text

from .database import engine
from .models import Inquiry, InquiryStatus


def initialize(connection: Connection) -> None:
    Inquiry.metadata.create_all(connection)
    # create_all skips existing tables. Upgrade pre-lease databases explicitly.
    connection.execute(text("""
        ALTER TABLE inquiries
            ADD COLUMN IF NOT EXISTS processing_token UUID,
            ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMPTZ,
            ADD COLUMN IF NOT EXISTS slack_notified_at TIMESTAMPTZ,
            ADD COLUMN IF NOT EXISTS urgency_delivery TEXT,
            ADD COLUMN IF NOT EXISTS review_delivery TEXT,
            ADD COLUMN IF NOT EXISTS review_retry_count INTEGER NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS review_next_retry_at TIMESTAMPTZ
    """))
    connection.execute(text("""
        CREATE UNIQUE INDEX IF NOT EXISTS ix_inquiries_processing_token
        ON inquiries (processing_token)
    """))
    connection.execute(text("""
        CREATE INDEX IF NOT EXISTS ix_inquiries_status_created_id
        ON inquiries (status, created_at, id)
    """))
    # P3 stores status as VARCHAR(12) with a named CHECK, not a native enum.
    constraint = connection.scalar(text("""
        SELECT pg_get_constraintdef(oid) FROM pg_constraint
        WHERE conrelid = 'inquiries'::regclass AND conname = 'ck_inquiries_status'
    """))
    if not constraint or "'resolved'" not in constraint:
        allowed = ", ".join(f"'{status.value}'" for status in InquiryStatus)
        connection.execute(text(f"""
            ALTER TABLE inquiries
                DROP CONSTRAINT IF EXISTS ck_inquiries_status,
                ADD CONSTRAINT ck_inquiries_status CHECK (status IN ({allowed}))
        """))


if __name__ == "__main__":
    with engine.begin() as connection:
        initialize(connection)
