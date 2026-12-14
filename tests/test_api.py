import asyncio
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select
from sqlalchemy.exc import SQLAlchemyError
from starlette.requests import Request

from app import main
from app.database import SessionLocal
from app.models import Inquiry
from app.schemas import InquiryRead


WEBHOOK = "/webhooks/inquiries"
KEY = "synthetic-webhook-key-for-tests-only"
LIMIT = 256 * 1024
BODY = {"source": "form", "external_id": "event-1", "raw_payload": {"message": "original"}}


@pytest.fixture
def public_client(db, monkeypatch):
    monkeypatch.setenv("WEBHOOK_API_KEY", KEY)
    with TestClient(main.app) as client:
        yield client


@pytest.fixture
def client(public_client):
    public_client.headers["X-API-Key"] = KEY
    return public_client


def row_count():
    with SessionLocal() as session:
        return session.scalar(select(func.count()).select_from(Inquiry))


@pytest.mark.parametrize("path", ["/health", "/health/db"])
def test_health(public_client, monkeypatch, path):
    monkeypatch.delenv("WEBHOOK_API_KEY")
    response = public_client.get(path)
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.fixture
def forbid_processing(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("Rejected request reached the body reader or database")

    monkeypatch.setattr(Request, "body", unexpected)
    monkeypatch.setattr(main.SessionLocal, "begin", unexpected)


@pytest.mark.parametrize("headers", [
    {}, {"X-API-Key": ""}, {"X-API-Key": "incorrect-key"},
    {"X-API-Key": KEY.swapcase()}, [("X-API-Key", KEY), ("X-API-Key", KEY)],
])
def test_unauthorized_before_body_or_database(public_client, forbid_processing, headers, caplog):
    response = public_client.post(WEBHOOK, headers=headers, json=BODY)
    assert response.status_code == 401
    assert response.json() == {"detail": "Unauthorized"}
    assert KEY not in caplog.text and "incorrect-key" not in caplog.text
    assert row_count() == 0


def test_authentication_precedes_size_and_content_checks(public_client, forbid_processing):
    response = public_client.post(WEBHOOK, content=b"x" * (LIMIT + 1))
    assert response.status_code == 401


@pytest.mark.parametrize("configured", [None, "", " " * 32, "short", KEY + " ", KEY + "\u00e9"])
def test_server_configuration_fails_closed(client, monkeypatch, forbid_processing, configured):
    if configured is None:
        monkeypatch.delenv("WEBHOOK_API_KEY")
    else:
        monkeypatch.setenv("WEBHOOK_API_KEY", configured)
    response = client.post(WEBHOOK, json=BODY)
    assert response.status_code == 503
    assert response.json() == {"detail": "Webhook authentication unavailable"}
    assert row_count() == 0


def test_openapi_marks_only_webhook_as_protected(public_client):
    schema = public_client.get("/openapi.json").json()
    assert schema["components"]["securitySchemes"]["APIKeyHeader"]["name"] == "X-API-Key"
    assert schema["paths"][WEBHOOK]["post"]["security"] == [{"APIKeyHeader": []}]
    for path in ("/health", "/health/db"):
        assert "security" not in schema["paths"][path]["get"]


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
    BODY | {"source": ""}, BODY | {"source": " \t\u2003"}, BODY | {"source": "x" * 101},
    BODY | {"external_id": ""}, BODY | {"external_id": "\n  "}, BODY | {"external_id": "x" * 256},
])
def test_invalid_webhook_rejected(client, body):
    response = client.post(WEBHOOK, json=body)
    assert response.status_code == 422
    assert response.json() == {"detail": "Invalid inquiry"}
    assert row_count() == 0


@pytest.mark.parametrize("field, value", [
    ("source", ""), ("source", " \t"), ("source", "s" * 101),
    ("external_id", ""), ("external_id", "\n "), ("external_id", "e" * 256),
])
def test_legacy_identifiers_are_readable_but_rejected_on_intake(client, db, field, value):
    body = BODY | {field: value}
    with SessionLocal.begin() as session:
        legacy = Inquiry(**body)
        session.add(legacy)
        session.flush()
        inquiry_id = legacy.id

    stored = db.read(inquiry_id)
    result = InquiryRead.model_validate(stored).model_dump(mode="json")
    assert result["id"] == inquiry_id
    assert result["source"] == body["source"]
    assert result["external_id"] == body["external_id"]
    assert result["raw_payload"] == body["raw_payload"]

    response = client.post(WEBHOOK, json=body)
    assert response.status_code == 422
    assert response.json() == {"detail": "Invalid inquiry"}
    assert row_count() == 1
    assert db.read(inquiry_id).updated_at == stored.updated_at


def test_preserves_identifiers_at_limits(client):
    body = BODY | {"source": " " + "\u00e9" * 98 + " ", "external_id": "ID" + "x" * 252 + " "}
    response = client.post(WEBHOOK, json=body)
    assert response.status_code == 201
    assert response.json()["source"] == body["source"]
    assert response.json()["external_id"] == body["external_id"]
    assert client.post(WEBHOOK, json=body).status_code == 200
    assert row_count() == 1


@pytest.mark.parametrize("content", [
    b'{"raw_payload":{"message":"private-customer-input"}}',
    b'{"raw_payload":"private-customer-input",',
    b'{"source":"private-customer-input\xff"}',
    json.dumps(BODY).encode("utf-16"),
    br'{"source":"a\u0000","external_id":"1","raw_payload":{}}',
    br'{"source":"a","external_id":"1","raw_payload":{"x":["\ud800"]}}',
    br'{"source":"a","external_id":"1","raw_payload":{"x":NaN}}',
    br'{"source":"a","external_id":"1","raw_payload":{"x":1e500}}',
])
def test_validation_never_echoes_input(client, content, caplog):
    response = client.post(WEBHOOK, content=content, headers={"Content-Type": "application/json"})
    assert response.status_code == 422
    assert response.json() == {"detail": "Invalid inquiry"}
    assert "private-customer-input" not in caplog.text
    assert KEY not in caplog.text
    assert row_count() == 0


@pytest.mark.parametrize("headers", [
    {}, {"Content-Type": "text/plain"}, {"Content-Type": "application/json; charset=utf-16"},
    {"Content-Type": "application/json", "Content-Encoding": "gzip"},
    [("Content-Type", "application/json"), ("Content-Type", "text/html")],
    [("Content-Type", "application/json"), ("Content-Encoding", "identity"), ("Content-Encoding", "br")],
])
def test_unsupported_representation_rejected_before_reading(client, headers, forbid_processing):
    response = client.post(WEBHOOK, content=json.dumps(BODY), headers=headers)
    assert response.status_code == 415
    assert row_count() == 0


@pytest.mark.parametrize("extra, expected", [(0, 201), (1, 413)])
def test_body_limit_in_bytes(client, extra, expected):
    body = BODY | {"raw_payload": {"message": "\u00e9" * 120_000}}
    data = json.dumps(body, ensure_ascii=False).encode().ljust(LIMIT + extra)
    headers = {"Content-Type": 'Application/JSON; charset="UTF-8"', "Content-Encoding": "identity"}
    response = client.post(WEBHOOK, content=data, headers=headers)
    assert response.status_code == expected
    assert row_count() == (1 if expected == 201 else 0)


@pytest.mark.parametrize("length, oversized, expected", [
    (None, False, 201), (None, True, 413), ("1", True, 413),
    ("1", False, 400), ("invalid", False, 400), (str(LIMIT + 1), False, 413),
])
def test_streamed_body_with_missing_or_misleading_length(public_client, length, oversized, expected):
    async def chunks():
        yield json.dumps(BODY).encode()
        if oversized:
            yield b" " * (LIMIT // 2)
            yield b" " * (LIMIT // 2)
            pytest.fail("The server continued reading after crossing the limit")

    async def send():
        headers = {"Content-Type": "application/json", "X-API-Key": KEY}
        if length is not None:
            headers["Content-Length"] = length
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app)) as session:
            return await session.post("http://testserver" + WEBHOOK, headers=headers, content=chunks())

    response = asyncio.run(send())
    assert response.request.headers.get("Content-Length") == length
    assert response.status_code == expected
    assert row_count() == (1 if expected == 201 else 0)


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
