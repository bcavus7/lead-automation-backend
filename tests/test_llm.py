import json
import traceback
from unittest.mock import Mock

import httpx2
import pytest
from openai import OpenAI

from app import llm
from app.schemas import InquiryAnalysis


PAYLOAD = {"message": "private-synthetic-inquiry"}
KEY = "fake-openai-key"


@pytest.fixture
def api(monkeypatch):
    """Exercise the installed SDK parser against in-memory Responses API messages."""
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    monkeypatch.setenv("OPENAI_MODEL", "offline-model")
    handler = Mock()

    def client(**settings):
        assert settings == {"api_key": KEY, "timeout": 30.0, "max_retries": 0}
        return OpenAI(
            **settings,
            http_client=httpx2.Client(
                transport=httpx2.MockTransport(handler), timeout=settings["timeout"]
            ),
        )

    monkeypatch.setattr(llm, "OpenAI", client)
    return handler


def response(content, status="completed"):
    return httpx2.Response(200, json={
        "id": "resp_test", "object": "response", "model": "offline-model",
        "created_at": 1700000000, "status": status, "error": None,
        "output": [{
            "id": "msg_test", "type": "message", "role": "assistant",
            "status": status, "content": content,
        }],
    })


def structured(data):
    return response([{"type": "output_text", "annotations": [], "text": json.dumps(data)}])


def test_sdk_parses_structured_output(api, analysis):
    api.return_value = structured(analysis.model_dump())
    result = llm.analyze_inquiry(PAYLOAD)
    assert isinstance(result, InquiryAnalysis)
    assert result == analysis
    api.assert_called_once()
    request = api.call_args.args[0]
    assert request.method == "POST" and request.url.path == "/v1/responses"
    body = json.loads(request.content)
    assert body["model"] == "offline-model" and body["store"] is False
    assert json.loads(body["input"]) == PAYLOAD
    assert PAYLOAD["message"] not in body["instructions"]
    output_format = body["text"]["format"]
    assert output_format["type"] == "json_schema" and output_format["strict"] is True
    assert set(output_format["schema"]["required"]) == set(InquiryAnalysis.model_fields)


def test_unavailable_contact_fields_stay_null(api, analysis):
    data = analysis.model_dump()
    data["extracted_data"] = dict.fromkeys(("name", "email", "phone", "company", "job_title"))
    api.return_value = structured(data)
    assert llm.analyze_inquiry(PAYLOAD).extracted_data.model_dump() == data["extracted_data"]


@pytest.mark.parametrize("invalid", [
    {"intent": "invalid"}, {"urgency": "critical"}, {"confidence": -0.01},
    {"confidence": 1.01}, {"confidence": "0.5"}, {"extracted_data": {}},
    {"intent": "spam", "draft_reply": "unsolicited reply"},
])
def test_invalid_structured_output_is_permanent(api, analysis, invalid):
    api.return_value = structured(analysis.model_dump() | invalid)
    with pytest.raises(llm.InquiryAnalysisError, match="invalid") as caught:
        llm.analyze_inquiry(PAYLOAD)
    assert not caught.value.retryable
    assert analysis.extracted_data.email not in "".join(traceback.format_exception(caught.value))
    api.assert_called_once()


def test_missing_key_stops_before_request(api, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY")
    with pytest.raises(llm.InquiryAnalysisError, match="OPENAI_API_KEY") as caught:
        llm.analyze_inquiry(PAYLOAD)
    assert not caught.value.retryable
    api.assert_not_called()


@pytest.mark.parametrize("result, expected", [
    (response([{"type": "refusal", "refusal": "private-refusal"}]), "refused"),
    (response([], "incomplete"), "did not complete"),
    (response([]), "no validated"),
])
def test_unusable_response_is_permanent(api, result, expected):
    api.return_value = result
    with pytest.raises(llm.InquiryAnalysisError, match=expected) as caught:
        llm.analyze_inquiry(PAYLOAD)
    assert not caught.value.retryable
    assert "private-refusal" not in str(caught.value)


@pytest.mark.parametrize("failure,retryable", [
    (httpx2.ConnectError, True), (httpx2.ReadTimeout, True), (429, True), (503, True),
    (400, False), (401, False), (403, False), (422, False),
])
def test_request_failure_is_classified_and_sanitized(api, failure, retryable, caplog):
    if isinstance(failure, int):
        api.return_value = httpx2.Response(failure, json={"error": {"message": "private-body"}})
    else:
        api.side_effect = failure("private-body")

    with pytest.raises(llm.InquiryAnalysisError) as caught:
        llm.analyze_inquiry(PAYLOAD)
    assert caught.value.retryable is retryable
    api.assert_called_once()
    diagnostics = "".join(traceback.format_exception(caught.value)) + caplog.text
    for secret in (KEY, PAYLOAD["message"], "private-body"):
        assert secret not in diagnostics
