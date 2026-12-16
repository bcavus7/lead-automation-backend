"""JSON application events with a deliberately small set of public fields."""

import json
import logging
from datetime import datetime, timezone
from typing import LiteralString

from .failures import safe_error
from .models import InquiryStatus


logger = logging.getLogger("app.events")


def configure_events() -> None:
    # Leave server, SDK and test-runner handlers and log levels alone.
    logger.setLevel(logging.INFO)
    if not logger.hasHandlers():
        logger.addHandler(logging.StreamHandler())


def log_event(
    event: LiteralString,
    inquiry_id: int | None = None,
    *,
    level: int = logging.INFO,
    status: InquiryStatus | None = None,
    reason: str | None = None,
    retry_count: int | None = None,
    delay_seconds: int | None = None,
    database_error: bool = False,
) -> None:
    # Never serialize ORM objects, arbitrary exceptions, requests or operator text.
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "level": logging.getLevelName(level),
        "event": event,
        "inquiry_id": inquiry_id,
        "status": status,
        "reason": safe_error(reason),
        "retry_count": retry_count,
        "delay_seconds": delay_seconds,
        "error_type": "SQLAlchemyError" if database_error else None,
    }
    logger.log(level, json.dumps({k: v for k, v in record.items() if v is not None}, separators=(",", ":")))
