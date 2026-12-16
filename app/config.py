import math
import os
import re
from dataclasses import dataclass, field
from functools import lru_cache
from hmac import compare_digest
from pathlib import Path

from dotenv import dotenv_values
from dotenv.main import resolve_variables
from pydantic import SecretStr
from sqlalchemy import URL, make_url
from sqlalchemy.exc import ArgumentError


ENV_FILE = Path(__file__).resolve().parents[1] / ".env"
DEFAULT_MODEL = "gpt-4.1-mini"
DATABASE_TLS_OPTIONS = frozenset({"sslmode", "sslrootcert", "sslcert", "sslkey"})
SSL_MODES = frozenset({"disable", "allow", "prefer", "require", "verify-ca", "verify-full"})


class ConfigError(RuntimeError):
    """Configuration errors identify the setting without including its value."""


CRM_INTENTS = frozenset({"sales", "support", "billing", "general"})
URGENCIES = ("low", "medium", "high")


@dataclass(frozen=True, slots=True)
class BusinessSettings:
    min_ai_confidence: float = 0.70
    notification_min_urgency: str = "high"
    crm_enabled: bool = True
    crm_intents: frozenset[str] = CRM_INTENTS
    review_intents: frozenset[str] = frozenset({"unknown"})

    def __post_init__(self) -> None:
        if (type(self.min_ai_confidence) not in (int, float)
                or not math.isfinite(self.min_ai_confidence) or not 0 <= self.min_ai_confidence <= 1):
            raise ConfigError("BUSINESS_MIN_AI_CONFIDENCE is invalid.")
        if self.notification_min_urgency not in (*URGENCIES, "off"):
            raise ConfigError("BUSINESS_NOTIFICATION_MIN_URGENCY is invalid.")
        if type(self.crm_enabled) is not bool:
            raise ConfigError("BUSINESS_CRM_ENABLED is invalid.")
        if (not isinstance(self.crm_intents, frozenset) or not self.crm_intents
                or not self.crm_intents <= CRM_INTENTS):
            raise ConfigError("BUSINESS_CRM_INTENTS is invalid.")
        if (not isinstance(self.review_intents, frozenset) or "unknown" not in self.review_intents
                or not self.review_intents <= CRM_INTENTS | {"spam", "unknown"}):
            raise ConfigError("BUSINESS_REVIEW_INTENTS is invalid.")


DEFAULT_BUSINESS = BusinessSettings()


def _intents(name: str, raw: str) -> frozenset[str]:
    items = [item.strip() for item in raw.split(",")]
    if "" in items or len(set(items)) != len(items):
        raise ConfigError(f"{name} is invalid.")
    return frozenset(items)


@lru_cache(maxsize=1)
def _file_defaults(path: Path, modified_ns: int) -> dict[str, str | None]:
    # Cache only the file parse. Process overrides are always read afresh.
    return dotenv_values(path, interpolate=False)


def _development_defaults() -> dict[str, str | None]:
    if os.getenv("PYTHON_DOTENV_DISABLED", "").casefold() in {"1", "true", "t", "yes", "y"}:
        return {}
    try:
        defaults = _file_defaults(ENV_FILE, ENV_FILE.stat().st_mtime_ns)
        if any("${" in value for value in defaults.values() if value):
            # Match load_dotenv(override=False) without mutating the process.
            return dict(resolve_variables(defaults.items(), override=False))
        return defaults
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError):
        raise ConfigError("Cannot read the development environment file.") from None


def _token(secret: SecretStr, name: str, minimum: int = 1) -> str:
    value = secret.get_secret_value()
    if len(value) < minimum or not value.isascii() or not value.isprintable() or " " in value:
        raise ConfigError(f"{name} is missing or invalid.")
    return value


@dataclass(frozen=True, slots=True)
class Settings:
    environment: str
    database_url: SecretStr
    webhook_api_key: SecretStr
    admin_api_key: SecretStr
    openai_api_key: SecretStr
    openai_model: str = field(repr=False)
    hubspot_access_token: SecretStr
    slack_webhook_url: SecretStr
    business: BusinessSettings

    def database(self) -> URL:
        raw = self.database_url.get_secret_value()
        # Keep query text out of the connection address parser.
        address, _, query = raw.partition("?")
        try:
            url = make_url(address).update_query_string(query, keep_blank_values=True)
        except (ArgumentError, ValueError):
            raise ConfigError("DATABASE_URL is missing or invalid.") from None
        if (
            url.drivername not in {"postgresql", "postgresql+psycopg"}
            or not url.host
            or "@" in url.host
            or not url.database
            or "#" in raw
            or any(c.isspace() for c in raw)
            or (url.port is not None and not 1 <= url.port <= 65535)
        ):
            raise ConfigError("DATABASE_URL is missing or invalid.")
        for name, value in url.query.items():
            # SQLAlchemy groups repeated names into tuples, including encoded aliases.
            if (
                name not in DATABASE_TLS_OPTIONS
                or not isinstance(value, str)
                or not value.strip()
                or not value.isprintable()
                or (name == "sslmode" and value not in SSL_MODES)
            ):
                raise ConfigError("DATABASE_URL is missing or invalid.")
        return url.set(drivername="postgresql+psycopg")

    def _check_separation(self) -> None:
        admin = self.admin_api_key.get_secret_value()
        webhook = self.webhook_api_key.get_secret_value()
        if admin and compare_digest(admin.encode(), webhook.encode()):
            raise ConfigError("ADMIN_API_KEY and WEBHOOK_API_KEY must differ.")

    def admin_key(self) -> str:
        self._check_separation()
        return _token(self.admin_api_key, "ADMIN_API_KEY", minimum=32)

    def webhook_key(self) -> str:
        self._check_separation()
        return _token(self.webhook_api_key, "WEBHOOK_API_KEY", minimum=32)

    def openai_key(self) -> str:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]*", self.openai_model):
            raise ConfigError("OPENAI_MODEL is invalid.")
        return _token(self.openai_api_key, "OPENAI_API_KEY")

    def hubspot_token(self) -> str:
        return _token(self.hubspot_access_token, "HUBSPOT_ACCESS_TOKEN")

    def slack_url(self) -> str:
        value = self.slack_webhook_url.get_secret_value()
        if not re.fullmatch(
            r"https://hooks\.slack(?:-gov)?\.com/services/[\w-]+/[\w-]+/[\w-]+", value, re.ASCII
        ):
            raise ConfigError("SLACK_WEBHOOK_URL is missing or invalid.")
        return value

    def validate_api(self) -> None:
        self.database()
        self._check_separation()
        if self.environment == "production":
            self.webhook_key()

    def validate_worker(self) -> None:
        self.database()
        if self.environment == "production":
            self.openai_key()
            self.hubspot_token()
            self.slack_url()


def get_settings() -> Settings:
    # Choose production before touching the local file. Never export file values.
    environment = os.getenv("APP_ENV", "development")
    if environment not in {"development", "production"}:
        raise ConfigError("APP_ENV must be development or production.")
    defaults = _development_defaults() if environment == "development" else {}
    if "APP_ENV" not in os.environ and defaults.get("APP_ENV", "development") != "development":
        raise ConfigError("Set APP_ENV in the process environment to select production.")

    def value(name: str, fallback: str = "") -> str:
        return os.environ.get(name, defaults.get(name, fallback) or "")

    policy = DEFAULT_BUSINESS
    try:
        confidence = float(value("BUSINESS_MIN_AI_CONFIDENCE", str(policy.min_ai_confidence)))
    except ValueError:
        raise ConfigError("BUSINESS_MIN_AI_CONFIDENCE is invalid.") from None
    enabled = value("BUSINESS_CRM_ENABLED", str(policy.crm_enabled).lower())
    if enabled not in ("true", "false"):
        raise ConfigError("BUSINESS_CRM_ENABLED is invalid.")

    return Settings(
        environment=environment,
        database_url=SecretStr(value("DATABASE_URL")),
        webhook_api_key=SecretStr(value("WEBHOOK_API_KEY")),
        admin_api_key=SecretStr(value("ADMIN_API_KEY")),
        openai_api_key=SecretStr(value("OPENAI_API_KEY").strip()),
        openai_model=value("OPENAI_MODEL").strip() or DEFAULT_MODEL,
        hubspot_access_token=SecretStr(value("HUBSPOT_ACCESS_TOKEN").strip()),
        slack_webhook_url=SecretStr(value("SLACK_WEBHOOK_URL").strip()),
        business=BusinessSettings(
            min_ai_confidence=confidence,
            notification_min_urgency=value("BUSINESS_NOTIFICATION_MIN_URGENCY", policy.notification_min_urgency),
            crm_enabled=enabled == "true",
            crm_intents=_intents(
                "BUSINESS_CRM_INTENTS", value("BUSINESS_CRM_INTENTS", ",".join(policy.crm_intents))
            ),
            review_intents=_intents(
                "BUSINESS_REVIEW_INTENTS", value("BUSINESS_REVIEW_INTENTS", "unknown")
            ) | {"unknown"},
        ),
    )
