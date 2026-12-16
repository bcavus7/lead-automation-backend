import os
import socket
from contextvars import ContextVar
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import httpx
import httpx2
import pytest
from sqlalchemy import make_url, text, update
from sqlalchemy.exc import ArgumentError, SQLAlchemyError
from sqlalchemy.schema import CreateSchema, DropSchema


TEST_DB = "lead_automation_pytest"
SENDER = {
    "name": "Jamie Van Doe", "email": "jamie+test@example.com",
    "company": "Example", "phone": "555-0100", "job_title": "Tester",
}


def _database_url():
    try:
        url = make_url(os.environ.get("TEST_DATABASE_URL", ""))
    except (ArgumentError, ValueError):
        raise pytest.UsageError("Set TEST_DATABASE_URL to a valid local PostgreSQL URL.") from None

    if (
        url.drivername not in {"postgresql", "postgresql+psycopg"}
        or url.host not in {"localhost", "127.0.0.1", "::1"}
        or url.database != TEST_DB
        or url.query
    ):
        raise pytest.UsageError(
            f"TEST_DATABASE_URL must target local PostgreSQL database {TEST_DB} "
            "without query parameters."
        )
    return url.set(drivername="postgresql+psycopg")


def pytest_configure(config):
    # The application constructs its engine at import time, before fixtures run.
    url = _database_url()
    guard = pytest.MonkeyPatch()
    config.add_cleanup(guard.undo)
    guard.setenv("APP_ENV", "development")
    for name in list(os.environ):
        if name.startswith("BUSINESS_"):
            guard.delenv(name)
    guard.delenv("OPENAI_MODEL", raising=False)
    guard.setenv("PYTHON_DOTENV_DISABLED", "1")
    guard.setenv("DATABASE_URL", url.render_as_string(hide_password=False))
    for name in ("PGHOSTADDR", "PGSERVICE", "PGOPTIONS", "OPENAI_BASE_URL"):
        guard.delenv(name, raising=False)
    for name in ("WEBHOOK_API_KEY", "ADMIN_API_KEY", "OPENAI_API_KEY", "HUBSPOT_ACCESS_TOKEN", "SLACK_WEBHOOK_URL"):
        guard.setenv(name, "")

    def blocked(*args, **kwargs):
        pytest.fail("Unexpected outbound request. Mock the integration transport.", pytrace=False)

    # Block the real transports even when an SDK uses its own async network backend.
    for module in (httpx, httpx2):
        guard.setattr(module.HTTPTransport, "handle_request", blocked)
        guard.setattr(module.AsyncHTTPTransport, "handle_async_request", blocked)

    # Windows creates a loopback socket pair for the TestClient event loop.
    making_pair = ContextVar("making_pair", default=False)
    socketpair = socket.socketpair
    resolve = socket.getaddrinfo

    def resolve_database(host, port, *args, **kwargs):
        if (host, port) != (url.host, url.port or 5432):
            blocked()
        return resolve(host, port, *args, **kwargs)

    def local_pair(*args, **kwargs):
        token = making_pair.set(True)
        try:
            return socketpair(*args, **kwargs)
        finally:
            making_pair.reset(token)

    def guarded_connect(connect):
        def connect_local(sock, address):
            if not making_pair.get() and address[:2] != (url.host, url.port or 5432):
                blocked()
            return connect(sock, address)

        return connect_local

    guard.setattr(socket, "socketpair", local_pair)
    guard.setattr(socket, "getaddrinfo", resolve_database)
    guard.setattr(socket.socket, "connect", guarded_connect(socket.socket.connect))
    guard.setattr(socket.socket, "connect_ex", guarded_connect(socket.socket.connect_ex))
    guard.setattr(socket.socket, "sendto", blocked)


class InquiryStore:
    """Use committed rows so the API, workers and heartbeat can each open sessions."""

    def __init__(self, sessions, model):
        self.sessions = sessions
        self.model = model

    def add(self, **fields):
        with self.sessions.begin() as session:
            fields.setdefault("raw_payload", {"message": "synthetic", "contact": SENDER})
            row = self.model(
                source="pytest", external_id=uuid4().hex,
                **fields,
            )
            session.add(row)
            session.flush()
            return row.id

    def read(self, inquiry_id):
        with self.sessions() as session:
            row = session.get(self.model, inquiry_id)
            assert row is not None, f"Missing inquiry {inquiry_id}"
            return row

    def change(self, inquiry_id, **fields):
        with self.sessions.begin() as session:
            result = session.execute(
                update(self.model).where(self.model.id == inquiry_id).values(**fields)
            )
            assert result.rowcount == 1


@pytest.fixture(scope="session")
def test_engine():
    from app.database import engine

    if engine.url != _database_url():
        raise pytest.UsageError("The application engine does not match TEST_DATABASE_URL.")
    try:
        with engine.connect() as conn:
            if conn.scalar(text("SELECT current_database()")) != TEST_DB:
                raise pytest.UsageError("PostgreSQL returned an unexpected database name.")
    except SQLAlchemyError:
        raise pytest.UsageError(f"Cannot connect to {TEST_DB}. Check TEST_DATABASE_URL.") from None
    yield engine
    engine.dispose()


@pytest.fixture
def db(test_engine):
    from app.database import SessionLocal
    from app.models import Inquiry

    schema = f"pytest_{uuid4().hex}"
    isolated = test_engine.execution_options(schema_translate_map={None: schema})
    with isolated.begin() as conn:
        conn.execute(CreateSchema(schema))
        Inquiry.metadata.create_all(conn)
    SessionLocal.configure(bind=isolated)
    try:
        yield InquiryStore(SessionLocal, Inquiry)
    finally:
        SessionLocal.configure(bind=test_engine)
        with test_engine.begin() as conn:
            conn.execute(DropSchema(schema, cascade=True))


@pytest.fixture
def analysis():
    from app.schemas import InquiryAnalysis

    return InquiryAnalysis(
        intent="support", urgency="medium", confidence=0.9,
        extracted_data=SENDER,
        draft_reply="Thanks for the details. Which version are you using?",
    )


@pytest.fixture
def services(monkeypatch, analysis):
    from app import pipeline

    mocks = SimpleNamespace(
        analyze=Mock(return_value=analysis), crm=Mock(return_value="1234"), slack=Mock(),
    )
    monkeypatch.setattr(pipeline, "analyze_inquiry", mocks.analyze)
    monkeypatch.setattr(pipeline, "upsert_contact", mocks.crm)
    monkeypatch.setattr(pipeline, "send_notification", mocks.slack)
    return mocks


@pytest.fixture
def http_stub(monkeypatch):
    """Queue HTTPX responses or exceptions and expose each actual request for assertions."""
    handler = Mock()
    transport = Mock(return_value=httpx.MockTransport(handler))
    monkeypatch.setattr(httpx, "HTTPTransport", transport)
    yield handler
    for call in transport.call_args_list:
        assert call.kwargs["retries"] == 0
    for call in handler.call_args_list:
        assert set(call.args[0].extensions["timeout"].values()) == {15.0}
