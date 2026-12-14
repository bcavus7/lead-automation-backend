import logging
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select
from sqlalchemy.exc import SQLAlchemyError

from app import main
from app.database import SessionLocal
from app.models import Inquiry


WEBHOOK = "/webhooks/inquiries"
BODY = {"source": "form", "external_id": "event-1", "raw_payload": {"message": "original"}}


@pytest.fixture
def client(db):
    with TestClient(main.app) as client:
        yield client


def row_count():
    with SessionLocal() as session:
        return session.scalar(select(func.count()).select_from(Inquiry))


@pytest.mark.parametrize("path", ["/health", "/health/db"])
def test_health(client, path):
    response = client.get(path)
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_webhook_persists_pending_inquiry(client, db):
    response = client.post(WEBHOOK, json=BODY)
    assert response.status_code == 201
    saved = response.json()
    assert saved["status"] == "pending"
    assert saved["retry_count"] == 0
    assert saved["intent"] is None and saved["crm_id"] is None
    assert {"processing_token", "lease_expires_at", "slack_notified_at"}.isdisjoint(saved)
    row = db.read(saved["id"])
    assert row.source == BODY["source"]
    assert row.external_id == BODY["external_id"]
    assert row.raw_payload == BODY["raw_payload"]
    assert row.status == "pending" and row.processing_token is None


@pytest.mark.parametrize("body", [
    {}, {"source": "form", "raw_payload": {}}, {"external_id": "1", "raw_payload": {}},
    {"source": "form", "external_id": "1"}, BODY | {"raw_payload": []},
    BODY | {"source": None}, BODY | {"external_id": 123},
])
def test_invalid_webhook_rejected(client, body):
    assert client.post(WEBHOOK, json=body).status_code == 422
    assert row_count() == 0


def test_duplicate_preserves_original_and_source_is_part_of_key(client, db):
    created = client.post(WEBHOOK, json=BODY)
    assert created.status_code == 201
    duplicate = client.post(WEBHOOK, json=BODY | {"raw_payload": {"message": "changed"}})
    assert duplicate.status_code == 200
    assert duplicate.json() == created.json()
    assert db.read(created.json()["id"]).raw_payload == BODY["raw_payload"]
    other = client.post(WEBHOOK, json=BODY | {"source": "email"})
    assert other.status_code == 201 and other.json()["id"] != created.json()["id"]
    assert row_count() == 2


def test_concurrent_submissions_return_the_same_winner(client, db):
    barrier = Barrier(6, timeout=10)

    def submit(index):
        barrier.wait()
        return client.post(WEBHOOK, json=BODY | {"raw_payload": {"index": index}})

    with ThreadPoolExecutor(max_workers=barrier.parties) as pool:
        responses = list(pool.map(submit, range(barrier.parties)))

    assert sorted(r.status_code for r in responses) == [200] * 5 + [201]
    winner = next(r.json() for r in responses if r.status_code == 201)
    assert all(r.json() == winner for r in responses)
    assert row_count() == 1
    assert db.read(winner["id"]).raw_payload == winner["raw_payload"]


def test_database_health_failure_leaves_liveness_available(client, monkeypatch):
    def offline():
        raise SQLAlchemyError("private database details")

    monkeypatch.setattr(main, "SessionLocal", offline)
    response = client.get("/health/db")
    assert response.status_code == 503
    assert response.json() == {"detail": "Database unavailable"}
    assert client.get("/health").status_code == 200


def test_webhook_rolls_back_after_insert_and_sanitizes_failure(client, test_engine, caplog):
    def reject_insert(conn, cursor, statement, parameters, context, many):
        if context.isinsert:
            raise SQLAlchemyError("private database details")

    event.listen(test_engine, "after_cursor_execute", reject_insert)
    try:
        with caplog.at_level(logging.ERROR):
            response = client.post(WEBHOOK, json=BODY)
    finally:
        event.remove(test_engine, "after_cursor_execute", reject_insert)

    assert response.status_code == 503
    assert response.json() == {"detail": "Database unavailable"}
    assert "SQLAlchemyError" in caplog.text
    assert "private database details" not in caplog.text
    assert "original" not in caplog.text
    assert row_count() == 0
    assert client.post(WEBHOOK, json=BODY).status_code == 201
