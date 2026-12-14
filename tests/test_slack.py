import json
import traceback

import httpx
import pytest

from app.slack import SlackError, send_notification


URL = "https://hooks.slack.com/services/TEST/TEST/private-webhook"
MESSAGE = "Synthetic *message* https://example.com"


@pytest.fixture(autouse=True)
def webhook(monkeypatch):
    monkeypatch.setenv("SLACK_WEBHOOK_URL", URL)


def test_plain_text_delivery_and_no_previews(http_stub):
    http_stub.return_value = httpx.Response(200, text="ok\n")
    assert send_notification(MESSAGE) is None
    http_stub.assert_called_once()
    request = http_stub.call_args.args[0]
    assert request.method == "POST" and str(request.url) == URL
    assert request.headers["content-type"] == "application/json"
    assert json.loads(request.content) == {
        "text": MESSAGE, "mrkdwn": False, "unfurl_links": False, "unfurl_media": False,
    }


@pytest.mark.parametrize("message", ["", " \t\n"])
def test_blank_message_is_rejected(http_stub, message):
    with pytest.raises(SlackError, match="nonempty") as caught:
        send_notification(message)
    assert not caught.value.retryable
    http_stub.assert_not_called()


def test_missing_webhook_is_permanent(http_stub, monkeypatch):
    monkeypatch.delenv("SLACK_WEBHOOK_URL")
    with pytest.raises(SlackError, match="SLACK_WEBHOOK_URL") as caught:
        send_notification(MESSAGE)
    assert not caught.value.retryable
    http_stub.assert_not_called()


@pytest.mark.parametrize("body", ["", "OK", "private-body", '{"ok":true}'])
def test_rejects_unexpected_acknowledgements(http_stub, body):
    http_stub.return_value = httpx.Response(200, text=body)
    with pytest.raises(SlackError, match="unexpected") as caught:
        send_notification(MESSAGE)
    assert not caught.value.retryable
    assert "private-body" not in str(caught.value)
    http_stub.assert_called_once()


@pytest.mark.parametrize("failure,retryable", [
    (httpx.ConnectError, True), (httpx.ReadTimeout, True), (429, True), (500, True),
    (400, False), (401, False), (403, False), (404, False),
])
def test_request_failure_is_classified_and_sanitized(http_stub, failure, retryable, caplog):
    if isinstance(failure, int):
        http_stub.return_value = httpx.Response(failure, text="private-body")
    else:
        http_stub.side_effect = failure(f"private-body {URL}")
    with pytest.raises(SlackError) as caught:
        send_notification(MESSAGE)
    assert caught.value.retryable is retryable
    http_stub.assert_called_once()
    diagnostics = "".join(traceback.format_exception(caught.value)) + caplog.text
    for secret in ("private-webhook", "private-body", MESSAGE):
        assert secret not in diagnostics
