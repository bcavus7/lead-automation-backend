from sqlalchemy import text

from .database import engine
from .models import Inquiry


if __name__ == "__main__":
    with engine.begin() as connection:
        Inquiry.metadata.create_all(connection)
        # create_all skips existing tables. Upgrade pre-lease databases explicitly.
        connection.execute(text("""
            ALTER TABLE inquiries
                ADD COLUMN IF NOT EXISTS processing_token UUID,
                ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMPTZ,
                ADD COLUMN IF NOT EXISTS slack_notified_at TIMESTAMPTZ
        """))
        connection.execute(text("""
            CREATE UNIQUE INDEX IF NOT EXISTS ix_inquiries_processing_token
            ON inquiries (processing_token)
        """))
