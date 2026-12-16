import httpx

from .config import ConfigError, get_settings
from .integrations import IntegrationError, retryable_status


class SlackError(IntegrationError):
    """Transient transport errors may still have delivered the message."""

    def __init__(self, message: str, *, retryable: bool = False, uncertain: bool = False):
        super().__init__(message, retryable=retryable)
        self.uncertain = uncertain


def send_notification(message: str) -> None:
    if not isinstance(message, str) or not message.strip():
        raise SlackError("Slack notification message must be nonempty text.")

    try:
        webhook_url = get_settings().slack_url()
    except ConfigError as error:
        raise SlackError(str(error)) from None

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
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
        raise SlackError("Slack connection failed.", retryable=True) from None
    except (httpx.InvalidURL, httpx.UnsupportedProtocol):
        raise SlackError("The Slack webhook URL is invalid.") from None
    except httpx.RequestError:
        raise SlackError("Slack delivery uncertain.", retryable=True, uncertain=True) from None

    if not response.is_success:
        raise SlackError(
            f"Slack notification request failed (HTTP {response.status_code}).",
            retryable=retryable_status(response.status_code),
            uncertain=response.status_code == 408 or response.status_code >= 500,
        )
    if response.text.strip() != "ok":
        raise SlackError("Slack returned an unexpected notification response.", uncertain=True)
