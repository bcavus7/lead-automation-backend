import logging

import httpx


# HTTPX logs full request URLs at INFO, including emails and Slack webhook secrets.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpx2").setLevel(logging.WARNING)
logging.getLogger("openai").setLevel(logging.WARNING)


class IntegrationError(RuntimeError):
    """A sanitized failure from an external service."""

    def __init__(self, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


def retryable_status(status_code: int) -> bool:
    return status_code == 429 or 500 <= status_code < 600


NETWORK_ERRORS = (httpx.NetworkError, httpx.RemoteProtocolError, httpx.ProxyError)
