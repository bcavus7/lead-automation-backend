from uuid import uuid4

import pytest
from sqlalchemy import insert, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateSchema, DropSchema

from app import init_db
from app.init_db import MigrationError, initialize
from app.models import Inquiry, InquiryAction


@pytest.mark.parametrize("baseline", ["fresh", "p3", "p5", "p6", "prelease"])
def test_repeatable_setup(test_engine, baseline):
    schema = "pytest_" + uuid4().hex
    with test_engine.begin() as conn:
        conn.execute(CreateSchema(schema))
        conn.execute(text(f"SET LOCAL search_path TO {schema}"))
        assert conn.scalar(text("SELECT current_schema()")) == schema
        if baseline in ("p3", "prelease"):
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
            if baseline == "prelease":
                conn.execute(text("""
                    ALTER TABLE inquiries DROP COLUMN processing_token, DROP COLUMN lease_expires_at,
                        DROP COLUMN slack_notified_at
                """))
            else:
                conn.execute(text("CREATE UNIQUE INDEX ix_inquiries_processing_token ON inquiries (processing_token)"))
        elif baseline == "fresh":
            initialize(conn)
        else:
            Inquiry.metadata.create_all(conn)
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
        if baseline != "prelease":
            conn.execute(text("UPDATE inquiries SET slack_notified_at=now() WHERE id=3"))
        if baseline == "p6":
            conn.execute(text("""
                UPDATE inquiries SET urgency_delivery='sent', review_delivery='scheduled',
                    review_retry_count=2, review_next_retry_at=now(), slack_notified_at=now()
                WHERE id=4
            """))
        if baseline in ("p5", "p6"):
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
            if baseline != "p6" or current["id"] != 4:
                assert current["review_retry_count"] == 0
                assert current["review_delivery"] is current["urgency_delivery"] is current["review_next_retry_at"] is None
        history = conn.execute(text("SELECT version, applied_at FROM schema_migrations")).all()
        assert len(history) == 1 and history[0].version == 1 and history[0].applied_at.tzinfo
        conn.execute(text("UPDATE inquiries SET status='resolved' WHERE id=4"))
        insert = text("""
            INSERT INTO inquiry_actions (inquiry_id, action, previous_status, new_status, reason)
            VALUES (:id, 'resolve', 'failed', 'resolved', 'Reviewed')
        """)
        conn.execute(insert, {"id": 4})
        initialize(conn)
        assert conn.scalar(text("SELECT status FROM inquiries WHERE id=4")) == "resolved"
        assert conn.execute(text("SELECT version, applied_at FROM schema_migrations")).all() == history
        assert conn.scalar(text("SELECT count(*) FROM inquiry_actions")) == (2 if baseline in ("p5", "p6") else 1)
        if baseline in ("p5", "p6"):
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


@pytest.fixture
def migration_schema(test_engine):
    schema = "pytest_" + uuid4().hex
    with test_engine.begin() as conn:
        conn.execute(CreateSchema(schema))
    try:
        yield schema
    finally:
        with test_engine.begin() as conn:
            conn.execute(DropSchema(schema, cascade=True))


def test_concurrent_migration_rejected_until_commit(test_engine, migration_schema):
    path = text(f"SET LOCAL search_path TO {migration_schema}")
    with test_engine.begin() as owner:
        owner.execute(path)
        initialize(owner)
        with test_engine.begin() as contender:
            contender.execute(path)
            contender.execute(text("SET LOCAL lock_timeout = '1s'"))
            with pytest.raises(MigrationError, match="in progress"):
                initialize(contender)
    with test_engine.begin() as conn:
        conn.execute(path)
        initialize(conn)
        assert conn.scalars(text("SELECT version FROM schema_migrations")).all() == [1]


@pytest.mark.parametrize("existing", [False, True])
def test_failed_upgrade_is_atomic(test_engine, migration_schema, monkeypatch, existing):
    def fail(conn):
        conn.execute(text("ALTER TABLE inquiries ADD COLUMN unfinished TEXT"))
        conn.execute(text("UPDATE inquiries SET status='failed'"))
        raise RuntimeError("Synthetic interruption")

    with test_engine.begin() as conn:
        conn.execute(text(f"SET LOCAL search_path TO {migration_schema}"))
        if existing:
            initialize(conn)
            conn.execute(text("""
                INSERT INTO inquiries (source, external_id, raw_payload) VALUES ('form', 'one', '{}')
            """))
        with monkeypatch.context() as patch:
            patch.setattr(init_db, "MIGRATIONS", (*init_db.MIGRATIONS, fail))
            with pytest.raises(RuntimeError, match="Synthetic interruption"):
                initialize(conn)
        if existing:
            assert conn.scalars(text("SELECT version FROM schema_migrations")).all() == [1]
            assert conn.scalar(text("SELECT status FROM inquiries")) == "pending"
            assert "unfinished" not in conn.execute(text("SELECT * FROM inquiries")).keys()
        else:
            assert conn.scalar(text("SELECT to_regclass('schema_migrations')")) is None
            assert conn.scalar(text("SELECT to_regclass('inquiries')")) is None
        initialize(conn)


@pytest.mark.parametrize("version", [-1, 0, 2, 999])
def test_reject_unsupported_history(test_engine, migration_schema, version):
    with test_engine.begin() as conn:
        conn.execute(text(f"SET LOCAL search_path TO {migration_schema}"))
        conn.execute(text("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TIMESTAMPTZ)"))
        conn.execute(text("INSERT INTO schema_migrations (version) VALUES (:v)"), {"v": version})
        with pytest.raises(MigrationError, match="Unsupported schema version"):
            initialize(conn)
        assert conn.scalars(text("SELECT version FROM schema_migrations")).all() == [version]
        assert conn.scalar(text("SELECT to_regclass('inquiries')")) is None


def test_incompatible_tracking_table_is_not_adopted(test_engine, migration_schema):
    with test_engine.begin() as conn:
        conn.execute(text(f"SET LOCAL search_path TO {migration_schema}"))
        conn.execute(text("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY)"))
        with pytest.raises(MigrationError, match="history table"):
            initialize(conn)
        assert conn.scalar(text("SELECT count(*) FROM schema_migrations")) == 0
        assert conn.scalar(text("SELECT to_regclass('inquiries')")) is None


def test_unknown_layout_stays_unversioned(test_engine, migration_schema):
    with test_engine.begin() as conn:
        conn.execute(text(f"SET LOCAL search_path TO {migration_schema}"))
        conn.execute(text("CREATE TABLE inquiries (id INTEGER PRIMARY KEY)"))
        with pytest.raises(MigrationError, match="Unsupported"):
            initialize(conn)
        assert conn.scalar(text("SELECT to_regclass('schema_migrations')")) is None
        assert conn.scalar(text("SELECT to_regclass('inquiry_actions')")) is None


def test_translated_schema_isolation(test_engine, migration_schema):
    isolated = test_engine.execution_options(schema_translate_map={None: migration_schema})
    with isolated.begin() as conn:
        original = conn.scalar(text("SHOW search_path"))
        initialize(conn)
        assert conn.scalar(text("SHOW search_path")) == original
        assert conn.scalar(text(f"SELECT version FROM {migration_schema}.schema_migrations")) == 1
        assert conn.scalar(text("SELECT to_regclass('schema_migrations')")) is None
