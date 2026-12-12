import os
from pathlib import Path

import httpx
from dotenv import load_dotenv

from .integrations import NETWORK_ERRORS, IntegrationError, retryable_status


class SlackError(IntegrationError):
    """The Slack notification could not be sent."""


def send_notification(message: str) -> None:
    if not isinstance(message, str) or not message.strip():
        raise SlackError("Slack notification message must be nonempty text.")

    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    webhook_url = os.getenv("SLACK_WEBHOOK_URL", "").strip()
    if not webhook_url:
        raise SlackError("SLACK_WEBHOOK_URL is required to send a notification.")

    try:
        with httpx.Client(timeout=15.0, transport=httpx.HTTPTransport(retries=0)) as client:
            response = client.post(
                webhook_url,
                json={
                    "text": message,
                    "mrkdwn": False,
                    "unfurl_links": False,
                    "unfurl_media": False,
                },
            )
    except httpx.TimeoutException:
        raise SlackError("Slack notification request timed out.", retryable=True) from None
    except (httpx.InvalidURL, httpx.UnsupportedProtocol):
        raise SlackError("The Slack webhook URL is invalid.") from None
    except NETWORK_ERRORS:
        raise SlackError("Slack connection failed.", retryable=True) from None
    except httpx.RequestError:
        raise SlackError("Slack notification request failed.") from None

    if not response.is_success:
        raise SlackError(
            f"Slack notification request failed (HTTP {response.status_code}).",
            retryable=retryable_status(response.status_code),
        )
    if response.text.strip() != "ok":
        raise SlackError("Slack returned an unexpected notification response.")
