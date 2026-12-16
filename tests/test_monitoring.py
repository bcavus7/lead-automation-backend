import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, text
from sqlalchemy.exc import SQLAlchemyError

from app import main, monitoring, pipeline, worker
from app.crm import CRMError
from app.init_db import initialize
from app.models import InquiryStatus
from app.slack import SlackError


PATH = "/admin/monitoring"
KEY = "synthetic-monitoring-admin-key-for-tests"
WEBHOOK = "synthetic-intake-monitoring-key-for-tests"
HEADERS = {"X-Admin-API-Key": KEY}


@pytest.fixture
def client(db, monkeypatch):
    monkeypatch.setenv("ADMIN_API_KEY", KEY)
    monkeypatch.setenv("WEBHOOK_API_KEY", WEBHOOK)
    with TestClient(main.app) as session:
        yield session


@pytest.fixture
def current(db):
    with db.sessions.begin() as session:
        initialize(session.connection())
    return db


def events(caplog):
    return [json.loads(r.getMessage()) for r in caplog.records if r.name == "app.events"]


@pytest.mark.parametrize("headers", [
    {}, {"X-API-Key": WEBHOOK}, {"X-Admin-API-Key": WEBHOOK},
    [("X-Admin-API-Key", KEY), ("X-Admin-API-Key", KEY)],
])
def test_auth_before_monitoring_database_access(client, headers, monkeypatch, caplog):
    monkeypatch.setattr(monitoring, "SessionLocal", lambda: pytest.fail("Unauthorized database access"))
    response = client.get(PATH, headers=headers)
    assert response.status_code == 401 and response.headers["cache-control"] == "no-store"
    assert KEY not in caplog.text + response.text and WEBHOOK not in caplog.text + response.text


def test_disabled_monitoring_and_public_health(client, monkeypatch, services):
    monkeypatch.delenv("ADMIN_API_KEY")
    assert client.get(PATH, headers=HEADERS).status_code == 503
    assert client.get("/health").json() == client.get("/health/db").json() == {"status": "ok"}
    for mock in vars(services).values():
        mock.assert_not_called()


def test_empty_snapshot_and_openapi(client, current, services):
    document = client.get("/openapi.json").json()
    assert document["paths"][PATH]["get"]["security"] == [{"AdminAPIKey": []}]
    response = client.get(PATH, headers=HEADERS)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    data = response.json()
    assert data["schema_compatible"] and data["expected_schema_version"] == 1
    metrics = data["metrics"]
    assert metrics.pop("status_counts") == {s.value: 0 for s in InquiryStatus}
    assert metrics.pop("oldest_pending_age_seconds") is None
    assert metrics and all(n == 0 for n in metrics.values())
    assert "worker" not in response.text
    for mock in vars(services).values():
        mock.assert_not_called()


def test_mixed_queue_uses_database_clock(client, current, services):
    with current.sessions() as session:
        now = session.scalar(text("SELECT now()"))
    past, future = now - timedelta(minutes=10), now + timedelta(hours=1)
    id = current.add(created_at=past, next_retry_at=future, retry_count=1,
                     raw_payload={"message": "private inquiry"}, draft_reply="private draft")
    before = current.read(id)
    current.add(next_retry_at=past, retry_count=2)
    current.add()
    for lease in (past, None, future):
        current.add(status="processing", lease_expires_at=lease, processing_token=uuid4())
    for due in (past, future):
        current.add(status="needs_review", review_delivery="scheduled", review_next_retry_at=due)
    for lease in (past, future):
        current.add(status="needs_review", review_delivery="sending", review_next_retry_at=past,
                    processing_token=uuid4(), lease_expires_at=lease)
    current.add(status="failed", review_delivery="exhausted", urgency_delivery="failed",
                last_error="private error", created_at=past - timedelta(days=2))
    current.add(status="needs_review", review_delivery="uncertain", urgency_delivery="uncertain")
    current.add(status="resolved", review_delivery="cancelled")
    current.add(status="completed", urgency_delivery="sent")
    response = client.get(PATH, headers=HEADERS)
    assert response.status_code == 200
    metrics = response.json()["metrics"]
    assert metrics.pop("oldest_pending_age_seconds") == pytest.approx(600, abs=5)
    assert metrics == {
        "status_counts": {"pending": 3, "processing": 3, "failed": 1, "needs_review": 5,
                          "completed": 1, "resolved": 1},
        "pending_backlog": 3, "ready_pending": 2, "scheduled_retries": 4,
        "scheduled_review_retries": 2, "due_retries": 2, "expired_processing_leases": 2,
        "expired_review_leases": 1, "failed_notifications": 2, "uncertain_notifications": 2,
    }
    assert "private" not in response.text
    assert current.read(id).updated_at == before.updated_at
    for mock in vars(services).values():
        mock.assert_not_called()


@pytest.mark.parametrize("drift", ["unversioned", "future", "missing_column", "malformed_history"])
def test_monitoring_never_repairs_schema(client, db, drift, caplog):
    with db.sessions.begin() as session:
        conn = session.connection()
        schema = conn.get_execution_options()["schema_translate_map"][None]
        conn.execute(text(f"SET LOCAL search_path TO {schema}"))
        if drift != "unversioned":
            initialize(conn)
            if drift == "future":
                conn.execute(text("INSERT INTO schema_migrations (version) VALUES (2)"))
            elif drift == "malformed_history":
                conn.execute(text("ALTER TABLE schema_migrations RENAME COLUMN version TO unexpected"))
            else:
                conn.execute(text("ALTER TABLE inquiries DROP COLUMN review_delivery"))
    response = client.get(PATH, headers=HEADERS)
    assert response.status_code == 503 and response.headers["cache-control"] == "no-store"
    assert response.json() == {"schema_compatible": False, "expected_schema_version": 1, "metrics": None}
    assert client.get("/health/db").status_code == 200
    assert events(caplog)[-1]["event"] == "schema_incompatible"
    with db.sessions() as session:
        inspector = inspect(session.connection())
        if drift == "unversioned":
            assert not inspector.has_table("schema_migrations", schema=schema)
        elif drift == "future":
            assert session.scalar(text(f"SELECT max(version) FROM {schema}.schema_migrations")) == 2
        elif drift == "malformed_history":
            assert "unexpected" in {c["name"] for c in inspector.get_columns("schema_migrations", schema=schema)}
        else:
            assert "review_delivery" not in {c["name"] for c in inspector.get_columns("inquiries", schema=schema)}


def test_monitoring_database_error_is_sanitized(client, monkeypatch, caplog):
    def offline():
        raise SQLAlchemyError("private database failure " + KEY)

    monkeypatch.setattr(monitoring, "SessionLocal", offline)
    response = client.get(PATH, headers=HEADERS)
    assert response.status_code == 503 and response.json() == {"detail": "Database unavailable"}
    assert response.headers["cache-control"] == "no-store"
    assert "private" not in caplog.text and KEY not in caplog.text
    assert events(caplog)[-1]["error_type"] == "SQLAlchemyError"


@pytest.mark.parametrize("review", [False, True])
def test_structured_processing_logs(client, db, analysis, services, caplog, review):
    analysis.draft_reply = "Private draft reply"
    services.crm.side_effect = CRMError("private provider error", retryable=not review)
    if review:
        services.slack.side_effect = SlackError("private token", retryable=True)
    payload = {"source": "private source", "external_id": "private external id",
               "raw_payload": {"message": "private payload", "contact": analysis.extracted_data.model_dump()}}
    for status in (201, 200):
        response = client.post("/webhooks/inquiries", headers={"X-API-Key": WEBHOOK}, json=payload)
        assert response.status_code == status
    id = response.json()["id"]
    pipeline.process_inquiry(worker.claim_next_inquiry()[0])
    records = events(caplog)
    assert [r["event"] for r in records[:4]] == [
        "inquiry_received", "inquiry_duplicate", "inquiry_claimed", "analysis_saved",
    ]
    assert all(r["inquiry_id"] == id and datetime.fromisoformat(r["timestamp"]).tzinfo for r in records)
    retry = records[-1]
    assert retry["event"] == ("review_retry_scheduled" if review else "retry_scheduled")
    assert retry["delay_seconds"] == 30 and retry["retry_count"] == 1
    assert retry["reason"].startswith("CRM sync failed.") and retry["level"] == "WARNING"
    if review:
        result = client.post(f"/admin/inquiries/{id}/resolve", headers=HEADERS, json={"reason": "private operator"})
        assert result.status_code == 200
        assert events(caplog)[-1]["event"] == "admin_resolve"
    for value in ("private", KEY, WEBHOOK, analysis.extracted_data.email):
        assert value.lower() not in caplog.text.lower()


def test_internal_failure_logs_no_exception_or_stored_data(client, services, caplog, db):
    id = db.add(last_error="private arbitrary reason")
    services.analyze.side_effect = RuntimeError("private exception")
    pipeline.process_inquiry(worker.claim_next_inquiry()[0])
    records = events(caplog)
    assert any(r["event"] == "processing_failed" and r["inquiry_id"] == id for r in records)
    assert records[-1]["status"] == "failed" and records[-1]["reason"] == "Internal processing failure."
    assert "private" not in caplog.text


def test_checkpoint_events_omit_provider_and_customer_values(client, db, services, analysis, caplog):
    analysis.urgency = "high"
    services.crm.return_value = "private-crm-id"
    id = db.add()
    pipeline.process_inquiry(worker.claim_next_inquiry()[0])
    records = events(caplog)
    assert [r["event"] for r in records] == [
        "inquiry_claimed", "analysis_saved", "crm_checkpoint_saved",
        "urgency_checkpoint_saved", "processing_finished",
    ]
    assert records[-1]["status"] == "completed" and all(r["inquiry_id"] == id for r in records)
    for value in ("private-crm-id", analysis.extracted_data.name, analysis.draft_reply, HEADERS["X-Admin-API-Key"]):
        assert value not in caplog.text
