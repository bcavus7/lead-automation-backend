import json
import traceback
from unittest.mock import Mock

import httpx
import pytest

from app.crm import CRMError, upsert_contact
from app.pipeline import LostClaim


CONTACTS = "/crm/v3/objects/contacts"
TOKEN = "fake-hubspot-token"


@pytest.fixture
def contact(analysis, monkeypatch):
    monkeypatch.setenv("HUBSPOT_ACCESS_TOKEN", TOKEN)
    return analysis.extracted_data


def test_create_contact_maps_all_fields_and_encodes_email(http_stub, contact):
    contact.email = "jamie/demo+test@example.com"
    http_stub.side_effect = [httpx.Response(404), httpx.Response(201, json={"id": 1234})]
    assert upsert_contact(contact) == "1234"
    lookup, create = [call.args[0] for call in http_stub.call_args_list]
    for request in (lookup, create):
        assert request.url.host == "api.hubapi.com"
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert lookup.method == "GET"
    assert lookup.url.raw_path == (
        f"{CONTACTS}/jamie%2Fdemo%2Btest%40example.com?idProperty=email".encode()
    )
    assert create.method == "POST" and create.url.path == CONTACTS
    assert json.loads(create.content) == {"properties": {
        "email": contact.email, "firstname": "Jamie", "lastname": "Van Doe",
        "phone": "555-0100", "company": "Example", "jobtitle": "Tester",
    }}


@pytest.mark.parametrize("conflict", [False, True], ids=["existing", "create-conflict"])
def test_update_preserves_missing_fields(http_stub, contact, conflict):
    contact.name = "Jamie"
    contact.phone = None
    contact.company = "  "
    contact.job_title = "\t"
    responses = [httpx.Response(404), httpx.Response(409)] if conflict else []
    http_stub.side_effect = responses + [
        httpx.Response(200, json={"id": "987"}), httpx.Response(200, json={"id": "987"}),
    ]
    assert upsert_contact(contact) == "987"
    requests = [call.args[0] for call in http_stub.call_args_list]
    expected = ["GET", "POST", "GET", "PATCH"] if conflict else ["GET", "PATCH"]
    assert [r.method for r in requests] == expected
    assert requests[-2].url == requests[0].url
    assert requests[-1].url.path == f"{CONTACTS}/987"
    assert json.loads(requests[-1].content) == {
        "properties": {"email": contact.email, "firstname": "Jamie"},
    }


@pytest.mark.parametrize("email", [None, "", " \t "])
def test_no_email_skips_requests_even_without_token(contact, http_stub, monkeypatch, email):
    monkeypatch.delenv("HUBSPOT_ACCESS_TOKEN")
    contact.email = email
    assert upsert_contact(contact) is None
    http_stub.assert_not_called()


def test_missing_credentials(contact, http_stub, monkeypatch):
    monkeypatch.delenv("HUBSPOT_ACCESS_TOKEN")
    with pytest.raises(CRMError, match="HUBSPOT_ACCESS_TOKEN") as caught:
        upsert_contact(contact)
    assert not caught.value.retryable
    http_stub.assert_not_called()


@pytest.mark.parametrize("lookup", [httpx.Response(404), httpx.Response(200, json={"id": "42"})])
def test_lost_ownership_stops_before_write(contact, http_stub, lookup):
    check = Mock(side_effect=[None, LostClaim()])
    http_stub.return_value = lookup
    with pytest.raises(LostClaim):
        upsert_contact(contact, check_ownership=check)
    assert check.call_count == 2
    http_stub.assert_called_once()
    assert http_stub.call_args.args[0].method == "GET"


@pytest.mark.parametrize("result", [
    httpx.Response(200, text="private-body"), httpx.Response(200, json={}),
    httpx.Response(200, json={"id": True}), httpx.Response(200, json={"id": " "}),
])
def test_malformed_success_response_is_permanent(http_stub, contact, result):
    http_stub.return_value = result
    with pytest.raises(CRMError) as caught:
        upsert_contact(contact)
    assert not caught.value.retryable
    assert "private-body" not in str(caught.value)
    http_stub.assert_called_once()


@pytest.mark.parametrize("failure,retryable", [
    (httpx.ConnectError, True), (httpx.ReadTimeout, True), (429, True), (502, True),
    (400, False), (401, False), (403, False), (422, False),
])
def test_request_failure_is_classified_and_sanitized(http_stub, contact, failure, retryable, caplog):
    if isinstance(failure, int):
        http_stub.return_value = httpx.Response(failure, text="private-body")
    else:
        http_stub.side_effect = failure("private-body")
    with pytest.raises(CRMError) as caught:
        upsert_contact(contact)
    assert caught.value.retryable is retryable
    http_stub.assert_called_once()
    diagnostics = "".join(traceback.format_exception(caught.value)) + caplog.text
    for secret in (TOKEN, "jamie", "private-body"):
        assert secret not in diagnostics
