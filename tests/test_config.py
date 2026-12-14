import logging
import os
import traceback
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from app import config, main, worker
from app.config import ConfigError, get_settings
from app.crm import CRMError, upsert_contact
from app.llm import InquiryAnalysisError, analyze_inquiry
from app.slack import SlackError, send_notification


WEBHOOK_KEY = "synthetic-webhook-secret-for-testing"
WORKER_VALUES = {
    "OPENAI_API_KEY": "synthetic-openai-secret",
    "HUBSPOT_ACCESS_TOKEN": "synthetic-hubspot-secret",
    "SLACK_WEBHOOK_URL": "https://hooks.slack.com/services/TEST/TEAM/synthetic-slack-secret",
}


@pytest.fixture
def local_file(tmp_path, monkeypatch):
    # Point at a disposable file before enabling local defaults.
    path = tmp_path / ".env"
    monkeypatch.setattr(config, "ENV_FILE", path)
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED")
    monkeypatch.delenv("APP_ENV")
    return path


@pytest.fixture
def production(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("WEBHOOK_API_KEY", WEBHOOK_KEY)
    for name, value in WORKER_VALUES.items():
        monkeypatch.setenv(name, value)


def test_development_defaults_without_file(local_file, monkeypatch):
    settings = get_settings()
    assert settings.environment == "development"
    assert settings.openai_model == "gpt-4.1-mini"
    settings.validate_api()
    settings.validate_worker()
    monkeypatch.setenv("OPENAI_MODEL", "  ")
    assert get_settings().openai_model == "gpt-4.1-mini"


def test_process_overrides_file_even_when_empty(local_file, monkeypatch):
    local_file.write_text("OPENAI_API_KEY=file-only\nOPENAI_MODEL=local-model\n", encoding="utf-8")
    monkeypatch.delenv("OPENAI_API_KEY")
    assert get_settings().openai_key() == "file-only"
    assert "OPENAI_API_KEY" not in os.environ
    monkeypatch.setenv("OPENAI_API_KEY", "injected")
    assert get_settings().openai_key() == "injected"
    monkeypatch.setenv("OPENAI_API_KEY", "")
    with pytest.raises(ConfigError, match="OPENAI_API_KEY"):
        get_settings().openai_key()
    monkeypatch.setenv("OPENAI_MODEL", "other-model")
    assert get_settings().openai_model == "other-model"
    monkeypatch.delenv("OPENAI_MODEL")
    assert get_settings().openai_model == "local-model"


def test_file_expansion_uses_fresh_process_overrides(local_file, monkeypatch):
    local_file.write_text("MODEL_NAME=file-model\nOPENAI_MODEL=${MODEL_NAME}\n", encoding="utf-8")
    monkeypatch.setenv("MODEL_NAME", "process-model")
    assert get_settings().openai_model == "process-model"
    monkeypatch.delenv("MODEL_NAME")
    assert get_settings().openai_model == "file-model"


def test_dotenv_disabled_ignores_local_file(local_file, monkeypatch):
    local_file.write_text("OPENAI_MODEL=local-model\n", encoding="utf-8")
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    assert get_settings().openai_model == "gpt-4.1-mini"


def test_development_defaults_refresh_after_file_change(local_file, monkeypatch):
    reader = Mock(wraps=config.dotenv_values)
    monkeypatch.setattr(config, "dotenv_values", reader)
    local_file.write_text("OPENAI_MODEL=first\n", encoding="utf-8")
    assert get_settings().openai_model == "first"
    assert get_settings().openai_model == "first"
    reader.assert_called_once()
    previous = local_file.stat().st_mtime_ns
    local_file.write_text("OPENAI_MODEL=second\n", encoding="utf-8")
    os.utime(local_file, ns=(previous, previous + 1_000_000_000))
    assert get_settings().openai_model == "second"


def test_production_never_reads_or_reuses_local_defaults(local_file, monkeypatch):
    local_file.write_text("OPENAI_API_KEY=file-only\n", encoding="utf-8")
    monkeypatch.delenv("OPENAI_API_KEY")
    assert get_settings().openai_key() == "file-only"
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setattr(config, "_development_defaults", lambda: pytest.fail("Read local defaults"))
    with pytest.raises(ConfigError, match="OPENAI_API_KEY"):
        get_settings().validate_worker()


def test_file_cannot_select_production(local_file):
    local_file.write_text("APP_ENV=production\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="APP_ENV"):
        get_settings()


@pytest.mark.parametrize("name", ["", "staging", "private-invalid-environment"])
def test_unsupported_environment(monkeypatch, name):
    monkeypatch.setenv("APP_ENV", name)
    with pytest.raises(ConfigError, match="APP_ENV") as caught:
        get_settings()
    assert "private-invalid-environment" not in str(caught.value)


@pytest.mark.parametrize("value", [
    None, "", "invalid", "sqlite:///file", "postgresql+asyncpg://localhost/db",
    "postgresql:///db", "postgresql://localhost/", "postgresql://localhost:65536/db",
    "postgresql://user:private-db-secret@localhost:bad-port/db",
    "postgresql://localhost/db?plugin=invalid",
    "postgresql://localhost/db?password=private-db-secret",
    "postgresql://user:private@db-secret@localhost/db",
])
def test_both_roles_reject_invalid_database_without_disclosure(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("DATABASE_URL")
    else:
        monkeypatch.setenv("DATABASE_URL", value)
    settings = get_settings()
    for validate in (settings.validate_api, settings.validate_worker):
        with pytest.raises(ConfigError, match="DATABASE_URL") as caught:
            validate()
        assert "private-db-secret" not in "".join(traceback.format_exception(caught.value))


def test_postgresql_url_uses_psycopg_and_keeps_tls_options(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:secret@localhost/db?sslmode=require")
    url = get_settings().database()
    assert url.drivername == "postgresql+psycopg"
    assert url.query["sslmode"] == "require"


@pytest.mark.parametrize("mode", ["disable", "allow", "prefer", "require", "verify-ca", "verify-full"])
def test_database_tls_options_preserve_connection_settings(monkeypatch, mode):
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql+psycopg://client:synthetic%40password@localhost:55432/db"
        f"?sslmode={mode}&sslrootcert=C%3A/cert%20files/root.crt"
        "&sslcert=/tls/client.crt&sslkey=/tls/client.key",
    )
    url = get_settings().database()
    assert (url.host, url.port, url.database) == ("localhost", 55432, "db")
    assert (url.username, url.password) == ("client", "synthetic@password")
    assert url.query == {
        "sslmode": mode, "sslrootcert": "C:/cert files/root.crt",
        "sslcert": "/tls/client.crt", "sslkey": "/tls/client.key",
    }


@pytest.mark.parametrize("query", [
    "host=other.example", "hostaddr=127.0.0.2", "port=6000", "dbname=other",
    "database=other", "user=other", "password=private-value", "passfile=private-file",
    "service=other", "connect_timeout=99", "options=private-options",
    "sslmode=require&%68ost=other.example", "private-name=private-value@other.example/db",
    "unsupported=", "unsupported", "sslmode=unknown", "sslmode=", "sslcert=%20",
    "sslrootcert=%00root", "sslkey=private%0Akey",
    "sslmode=require&sslmode=require", "sslcert=one&sslcert=two",
    "sslrootcert=&sslrootcert=two", "sslkey=one&%73slkey=two",
])
def test_rejected_database_options_are_sanitized(monkeypatch, query, caplog):
    monkeypatch.setenv("DATABASE_URL", f"postgresql://localhost:55432/db?{query}")
    with pytest.raises(ConfigError) as caught:
        get_settings().database()
    assert str(caught.value) == "DATABASE_URL is missing or invalid."
    diagnostics = "".join(traceback.format_exception(caught.value)) + caplog.text
    for marker in ("private-name", "private-value", "private-file", "private-options", "other.example"):
        assert marker not in diagnostics


def test_production_api_starts_without_worker_credentials(production, monkeypatch):
    for name in WORKER_VALUES:
        monkeypatch.delenv(name)
    monkeypatch.setenv("OPENAI_MODEL", "invalid model")
    with TestClient(main.app) as client:
        assert client.get("/health").json() == {"status": "ok"}


@pytest.mark.parametrize("key", [None, "", "s" * 31, " " * 32, WEBHOOK_KEY + " ", WEBHOOK_KEY + "\xe9"])
def test_production_api_fails_at_startup(production, monkeypatch, key):
    if key is None:
        monkeypatch.delenv("WEBHOOK_API_KEY")
    else:
        monkeypatch.setenv("WEBHOOK_API_KEY", key)
    with pytest.raises(ConfigError, match="WEBHOOK_API_KEY"):
        with TestClient(main.app):
            pytest.fail("API started without valid authentication")


def test_production_worker_requires_no_webhook_key(production, monkeypatch):
    monkeypatch.delenv("WEBHOOK_API_KEY")
    monkeypatch.setenv("OPENAI_MODEL", " ")
    get_settings().validate_worker()


@pytest.mark.parametrize("name", WORKER_VALUES)
def test_missing_production_credential_stops_worker_before_claim(production, monkeypatch, name):
    monkeypatch.delenv(name)
    claim = Mock(side_effect=AssertionError("Worker attempted to claim work"))
    monkeypatch.setattr(worker, "claim_next_inquiry", claim)
    with pytest.raises(ConfigError, match=name):
        worker.main()
    claim.assert_not_called()


@pytest.mark.parametrize("name, value", [
    ("OPENAI_API_KEY", "private-invalid\nkey"),
    ("OPENAI_MODEL", "private-invalid model"),
    ("HUBSPOT_ACCESS_TOKEN", "private-invalid token"),
    ("SLACK_WEBHOOK_URL", "http://hooks.slack.com/services/A/B/private-invalid"),
    ("SLACK_WEBHOOK_URL", "https://hooks.slack.com.example.org/services/A/B/private-invalid"),
    ("SLACK_WEBHOOK_URL", "https://hooks.slack.com/services/private-invalid"),
])
def test_invalid_worker_settings_are_sanitized(production, monkeypatch, name, value, caplog):
    monkeypatch.setenv(name, value)
    with pytest.raises(ConfigError, match=name) as caught:
        get_settings().validate_worker()
    assert "private-invalid" not in "".join(traceback.format_exception(caught.value)) + caplog.text


def test_settings_protect_secrets_in_representations_and_logs(production, monkeypatch, caplog):
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:private-db-secret@localhost/db")
    settings = get_settings()
    with caplog.at_level(logging.INFO):
        logging.getLogger(__name__).info("Settings %s", settings)
    diagnostics = str(settings) + repr(settings) + caplog.text
    for secret in (WEBHOOK_KEY, "private-db-secret", "synthetic-openai-secret",
                   "synthetic-hubspot-secret", "synthetic-slack-secret"):
        assert secret not in diagnostics


def test_development_invalid_credentials_remain_permanent_integration_errors(
    monkeypatch, analysis, http_stub
):
    for name in WORKER_VALUES:
        monkeypatch.setenv(name, "invalid private-value")
    get_settings().validate_worker()
    with pytest.raises(InquiryAnalysisError) as llm_error:
        analyze_inquiry({})
    with pytest.raises(CRMError) as crm_error:
        upsert_contact(analysis.extracted_data)
    with pytest.raises(SlackError) as slack_error:
        send_notification("synthetic")
    for caught in (llm_error, crm_error, slack_error):
        assert not caught.value.retryable
        assert "private-value" not in str(caught.value)
    http_stub.assert_not_called()
