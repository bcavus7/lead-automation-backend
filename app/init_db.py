"""Explicit PostgreSQL migrations. Run with python -m app.init_db."""

import re

from sqlalchemy import Connection, inspect, text
from sqlalchemy.exc import SQLAlchemyError

from .database import engine
from .models import Inquiry, InquiryAction, InquiryStatus


class MigrationError(RuntimeError):
    """A schema or lock precondition failed."""


_LEASE = {"processing_token", "lease_expires_at", "slack_notified_at"}
_DELIVERY = {"urgency_delivery", "review_delivery", "review_retry_count", "review_next_retry_at"}


def _check_layout(connection: Connection, *, current: bool) -> None:
    """Recognize complete project layouts before adopting an unversioned database."""
    inspector = inspect(connection)
    tables = set(inspector.get_table_names(schema=connection.scalar(text("SELECT current_schema()"))))
    if not current and not tables.intersection({"inquiries", "inquiry_actions"}):
        return
    if "inquiries" not in tables:
        raise MigrationError("Missing inquiries table.")

    actions = "inquiry_actions" in tables
    missing = set(Inquiry.__table__.columns.keys()) - {c["name"] for c in inspector.get_columns("inquiries")}
    if current:
        supported = actions and not missing
    elif actions:
        supported = missing in (set(), _DELIVERY)
    else:
        supported = missing in (_DELIVERY, _DELIVERY | _LEASE)
    if not supported:
        raise MigrationError("Unsupported inquiry schema layout.")

    models = (Inquiry, InquiryAction) if actions else (Inquiry,)
    for model in models:
        table = model.__table__
        if inspector.get_pk_constraint(table.name)["constrained_columns"] != ["id"]:
            raise MigrationError("Unsupported primary key.")
        columns = inspector.get_columns(table.name)
        for column in columns:
            expected = table.columns.get(column["name"])
            if expected is None or expected.nullable != column["nullable"]:
                raise MigrationError("Unsupported column layout.")
            actual_type = column["type"].compile(dialect=connection.dialect)
            expected_type = expected.type.compile(dialect=connection.dialect)
            if actual_type != expected_type and (actual_type, expected_type) != ("DOUBLE PRECISION", "FLOAT"):
                raise MigrationError("Unsupported column type.")
        if table.name == "inquiry_actions" and len(columns) != len(table.columns):
            raise MigrationError("Incomplete administrative history table.")

    unique = inspector.get_unique_constraints("inquiries")
    if not any(c["column_names"] == ["source", "external_id"] for c in unique):
        raise MigrationError("Missing inquiry identity constraint.")
    if actions and not any(
        fk["constrained_columns"] == ["inquiry_id"] and fk["referred_table"] == "inquiries"
        and fk["referred_columns"] == ["id"] and fk["referred_schema"] is None
        for fk in inspector.get_foreign_keys("inquiry_actions")
    ):
        raise MigrationError("Missing inquiry history reference.")

    checks = inspector.get_check_constraints("inquiries")
    status = next((c["sqltext"] for c in checks if c["name"] == "ck_inquiries_status"), "")
    allowed = {s.value for s in InquiryStatus}
    if not actions:
        allowed.remove("resolved")
    if set(re.findall(r"'([^']+)'", status)) != allowed:
        raise MigrationError("Unsupported inquiry status constraint.")


def _baseline(connection: Connection) -> None:
    _check_layout(connection, current=False)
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
    _check_layout(connection, current=True)


# Append new steps in order. Version 1 adopts the previously unversioned P6 layout.
MIGRATIONS = (_baseline,)


def _select_schema(connection: Connection) -> str:
    # Raw SQL must target the same schema as SQLAlchemy's translated DDL.
    mapping = connection.get_execution_options().get("schema_translate_map") or {}
    schema = mapping.get(None) or connection.scalar(text("SELECT current_schema()"))
    if not schema:
        raise MigrationError("No target schema selected.")
    original = connection.scalar(text("SHOW search_path"))
    connection.execute(text("SELECT set_config('search_path', quote_ident(:schema), true)"), {"schema": schema})
    if connection.scalar(text("SELECT current_schema()")) != schema:
        raise MigrationError("Target schema is unavailable.")
    return original


def _versions(connection: Connection) -> list[int]:
    history = inspect(connection)
    columns = history.get_columns("schema_migrations")
    if not any(c["name"] == "version" for c in columns):
        raise MigrationError("Unsupported migration history table.")
    versions = list(connection.scalars(
        text("SELECT version FROM schema_migrations ORDER BY version LIMIT :limit"),
        {"limit": len(MIGRATIONS) + 1},
    ))
    if len(versions) > len(MIGRATIONS) or versions != list(range(1, len(versions) + 1)):
        raise MigrationError("Unsupported schema version or incomplete migration history.")
    if (
        {c["name"]: c["type"].compile(dialect=connection.dialect) for c in columns}
        != {"version": "INTEGER", "applied_at": "TIMESTAMP WITH TIME ZONE"}
        or any(c["nullable"] for c in columns)
        or history.get_pk_constraint("schema_migrations")["constrained_columns"] != ["version"]
    ):
        raise MigrationError("Unsupported migration history table.")
    return versions


def check_current_schema(connection: Connection) -> None:
    """Verify P7 history and layout without taking migration locks or running DDL."""
    original = _select_schema(connection)
    if not inspect(connection).has_table("schema_migrations") or len(_versions(connection)) != len(MIGRATIONS):
        raise MigrationError("Database schema is not current.")
    _check_layout(connection, current=True)
    connection.execute(text("SELECT set_config('search_path', :path, true)"), {"path": original})


def initialize(connection: Connection) -> None:
    """Apply pending steps atomically within the caller's transaction."""
    with connection.begin_nested():
        original = _select_schema(connection)
        locked = connection.scalar(text("""
            SELECT pg_try_advisory_xact_lock(hashtext('lead_automation.init_db'), hashtext(current_schema()))
        """))
        if not locked:
            raise MigrationError("Another schema migration is in progress.")

        connection.execute(text("""
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
            )
        """))
        versions = _versions(connection)
        if len(versions) == len(MIGRATIONS):
            _check_layout(connection, current=True)
        for version, migrate in enumerate(MIGRATIONS, start=1):
            if version > len(versions):
                migrate(connection)
                connection.execute(text("INSERT INTO schema_migrations (version) VALUES (:v)"), {"v": version})
        connection.execute(text("SELECT set_config('search_path', :path, true)"), {"path": original})


if __name__ == "__main__":
    try:
        with engine.begin() as connection:
            initialize(connection)
    except MigrationError as error:
        raise SystemExit(str(error)) from None
    except SQLAlchemyError:
        raise SystemExit("Migration failed. Check database access and schema compatibility.") from None
    print(f"Database schema version {len(MIGRATIONS)} verified.")
