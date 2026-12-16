from uuid import uuid4

import pytest
from sqlalchemy import insert, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateSchema, DropSchema

from app.init_db import initialize
from app.models import InquiryAction


@pytest.mark.parametrize("baseline", ["fresh", "p3", "p5"])
def test_repeatable_setup(test_engine, baseline):
    schema = "pytest_" + uuid4().hex
    with test_engine.begin() as conn:
        conn.execute(CreateSchema(schema))
        conn.execute(text(f"SET LOCAL search_path TO {schema}"))
        assert conn.scalar(text("SELECT current_schema()")) == schema
        if baseline == "p3":
            conn.execute(text("""
                CREATE TABLE inquiries (
                    id SERIAL PRIMARY KEY, external_id TEXT NOT NULL, source TEXT NOT NULL,
                    raw_payload JSONB NOT NULL, status VARCHAR(12) NOT NULL DEFAULT 'pending',
                    intent TEXT, urgency TEXT, confidence FLOAT, extracted_data JSONB, draft_reply TEXT,
                    crm_id TEXT, retry_count INTEGER NOT NULL DEFAULT 0, next_retry_at TIMESTAMPTZ,
                    processing_token UUID, lease_expires_at TIMESTAMPTZ, slack_notified_at TIMESTAMPTZ,
                    last_error TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    CONSTRAINT uq_inquiries_source_external_id UNIQUE (source, external_id),
                    CONSTRAINT ck_inquiries_status CHECK
                        (status IN ('pending','processing','completed','failed','needs_review'))
                )
            """))
            conn.execute(text("CREATE UNIQUE INDEX ix_inquiries_processing_token ON inquiries (processing_token)"))
        else:
            initialize(conn)
            if baseline == "p5":
                # Reproduce the P5 tables before seeding this disposable schema.
                conn.execute(text("""
                    ALTER TABLE inquiries DROP COLUMN urgency_delivery, DROP COLUMN review_delivery,
                        DROP COLUMN review_retry_count, DROP COLUMN review_next_retry_at
                """))
        for status in ("pending", "processing", "completed", "failed", "needs_review"):
            conn.execute(text("""
                INSERT INTO inquiries (external_id, source, status, raw_payload, crm_id, retry_count)
                VALUES (:external, 'test', :status, '{"message": "original"}', '123', 2)
            """), {"status": status, "external": status})
        conn.execute(text("UPDATE inquiries SET slack_notified_at=now() WHERE id=3"))
        if baseline == "p5":
            conn.execute(text("UPDATE inquiries SET status='resolved' WHERE id=5"))
            conn.execute(text("""
                INSERT INTO inquiry_actions (inquiry_id, action, previous_status, new_status, reason)
                VALUES (5, 'resolve', 'needs_review', 'resolved', 'Earlier action')
            """))
        rows = text("SELECT * FROM inquiries ORDER BY id")
        before = conn.execute(rows).mappings().all()
        initialize(conn)
        after = conn.execute(rows).mappings().all()
        assert len(after) == len(before)
        for old, current in zip(before, after):
            assert {key: current[key] for key in old} == dict(old)
            assert current["review_retry_count"] == 0
            assert current["review_delivery"] is current["urgency_delivery"] is current["review_next_retry_at"] is None
        conn.execute(text("UPDATE inquiries SET status='resolved' WHERE id=4"))
        insert = text("""
            INSERT INTO inquiry_actions (inquiry_id, action, previous_status, new_status, reason)
            VALUES (:id, 'resolve', 'failed', 'resolved', 'Reviewed')
        """)
        conn.execute(insert, {"id": 4})
        initialize(conn)
        assert conn.scalar(text("SELECT status FROM inquiries WHERE id=4")) == "resolved"
        assert conn.scalar(text("SELECT count(*) FROM inquiry_actions")) == (2 if baseline == "p5" else 1)
        if baseline == "p5":
            assert conn.scalar(text("SELECT reason FROM inquiry_actions WHERE inquiry_id=5")) == "Earlier action"
        assert conn.scalar(text("SELECT to_regclass('ix_inquiry_actions_inquiry_id_id')")) is not None
        assert conn.scalar(text("SELECT to_regclass('ix_inquiries_status_created_id')")) is not None
        with pytest.raises(IntegrityError), conn.begin_nested():
            conn.execute(insert, {"id": 999})
        with pytest.raises(IntegrityError), conn.begin_nested():
            conn.execute(text("UPDATE inquiries SET status='invalid' WHERE id=1"))
        conn.execute(DropSchema(schema, cascade=True))


@pytest.mark.parametrize("action,previous,new", [
    ("archive", "failed", "resolved"),
    ("resolve", "completed", "resolved"),
    ("resolve", "failed", "pending"),
    ("retry", "needs_review", "resolved"),
])
def test_invalid_action_constraint(db, action, previous, new):
    id = db.add(status="failed")
    with db.sessions.begin() as session:
        with pytest.raises(IntegrityError) as error, session.begin_nested():
            session.execute(insert(InquiryAction).values(
                inquiry_id=id, action=action, previous_status=previous,
                new_status=new, reason="Synthetic constraint test",
            ))
        assert error.value.orig.sqlstate == "23514"  # PostgreSQL check_violation
        assert session.scalar(select(InquiryAction.id)) is None
