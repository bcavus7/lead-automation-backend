"""Delivery failures, lost acknowledgments and alert-only recovery on isolated rows."""

from datetime import datetime, timezone
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from app import crm, main, pipeline, slack, worker
from app.llm import InquiryAnalysisError


PAST = datetime(2020, 1, 1, tzinfo=timezone.utc)
REASON = "Inquiry analysis failed (provider_failure)."
FAILED = " Review notification failed."
CRM = "CRM sync failed."


@pytest.fixture
def operator(monkeypatch):
    key = "synthetic-admin-key-for-delivery-tests"
    monkeypatch.setenv("ADMIN_API_KEY", key)
    with TestClient(main.app, headers={"X-Admin-API-Key": key}) as client:
        yield client


def run(db, id, *, expired=False):
    item, abandoned = worker.claim_next_inquiry()
    assert item.id == id and abandoned is expired
    pipeline.process_inquiry(item, abandoned=abandoned)
    return db.read(id)


def act(operator, id, operation):
    return operator.post(f"/admin/inquiries/{id}/{operation}", json={"reason": "Checked delivery"})


@pytest.mark.parametrize("failure", ["conflict", "timeout", "connection", 429, 503])
def test_reconcile_create_before_retry(db, services, http_stub, monkeypatch, failure):
    monkeypatch.setenv("HUBSPOT_ACCESS_TOKEN", "synthetic")
    monkeypatch.setattr(pipeline, "upsert_contact", crm.upsert_contact)
    responses = {
        "conflict": [httpx.Response(409), httpx.Response(404)],
        "timeout": [httpx.ReadTimeout("private")],
        "connection": [httpx.ConnectError("private")],
    }
    failed = responses[failure] if failure in responses else [httpx.Response(failure)]
    http_stub.side_effect = [
        httpx.Response(404), *failed,
        httpx.Response(200, json={"id": "42"}), httpx.Response(200, json={"id": "42"}),
    ]
    id = db.add()
    row = run(db, id)
    assert row.status == "pending" and row.last_error == CRM and row.retry_count == 1
    assert row.crm_id is None and worker.claim_next_inquiry() is None
    db.change(id, next_retry_at=PAST)
    row = run(db, id)
    assert row.status == "completed" and row.crm_id == "42"
    methods = [call.args[0].method for call in http_stub.call_args_list]
    expected = ["GET", "POST"] + (["GET"] if failure == "conflict" else [])
    assert methods == expected + ["GET", "PATCH"]
    services.analyze.assert_called_once()


def test_wrong_crm_id_is_never_checkpointed(db, services, http_stub, monkeypatch):
    monkeypatch.setenv("HUBSPOT_ACCESS_TOKEN", "synthetic")
    monkeypatch.setattr(pipeline, "upsert_contact", crm.upsert_contact)
    http_stub.side_effect = [httpx.Response(200, json={"id": value}) for value in ("42", "99")]
    row = run(db, db.add())
    assert row.status == "needs_review" and row.last_error == CRM and row.crm_id is None


@pytest.mark.parametrize("committed", [True, False])
def test_crm_checkpoint_error_reconciles(db, services, monkeypatch, committed, caplog):
    original = pipeline._save_progress

    def fail_checkpoint(item, **fields):
        if "crm_id" in fields:
            if committed:
                original(item, **fields)
            raise SQLAlchemyError("private checkpoint")
        original(item, **fields)

    id = db.add()
    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "_save_progress", fail_checkpoint)
        row = run(db, id)
    assert row.status == "pending" and row.last_error == CRM
    assert row.crm_id == ("1234" if committed else None)
    db.change(id, next_retry_at=PAST)
    final = run(db, id)
    assert final.status == "completed" and final.crm_id == "1234"
    assert services.crm.call_count == (1 if committed else 2)
    services.analyze.assert_called_once()
    assert "private checkpoint" not in caplog.text


def test_takeover_after_crm_prevents_slack(db, services, analysis):
    analysis.urgency = "high"
    id = db.add()
    replacement = uuid4()

    def takeover(*args, **kwargs):
        db.change(id, processing_token=replacement)
        return "lost"

    services.crm.side_effect = takeover
    row = run(db, id)
    assert row.processing_token == replacement and row.crm_id is None
    services.slack.assert_not_called()


@pytest.mark.parametrize("crm_recovers", [False, True])
def test_uncertain_review_survives_manual_retry(db, services, analysis, operator, crm_recovers):
    analysis.urgency = "high"
    error = crm.CRMError("private")
    services.crm.side_effect = [error, "42" if crm_recovers else error]
    services.slack.side_effect = [slack.SlackError("private", uncertain=True), None]
    id = db.add()
    first = run(db, id)
    assert first.last_error == CRM + FAILED and first.review_delivery == "uncertain"
    assert first.review_next_retry_at is None
    assert act(operator, id, "retry").status_code == 200
    final = run(db, id)
    assert final.review_delivery == "uncertain"
    assert final.status == ("completed" if crm_recovers else "needs_review")
    assert services.slack.call_count == (2 if crm_recovers else 1)
    if crm_recovers:
        assert final.urgency_delivery == "sent"
        assert services.slack.call_args.args[0].endswith("High urgency")
    services.analyze.assert_called_once()


@pytest.mark.parametrize("result,expected", [
    (httpx.ConnectTimeout, "scheduled"), (httpx.PoolTimeout, "scheduled"), (429, "scheduled"),
    (400, "failed"), (403, "failed"), (408, "uncertain"), (500, "uncertain"),
    (httpx.ReadTimeout, "uncertain"), (httpx.WriteError, "uncertain"),
    (httpx.RemoteProtocolError, "uncertain"), (200, "uncertain"),
])
def test_urgency_outcomes(db, services, analysis, monkeypatch, http_stub, operator, result, expected):
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.slack.com/services/TEST/TEAM/private")
    monkeypatch.setattr(pipeline, "send_notification", slack.send_notification)
    analysis.urgency = "high"
    if isinstance(result, int):
        http_stub.return_value = httpx.Response(result, text="private body")
    else:
        http_stub.side_effect = result("private")
    id = db.add()
    row = run(db, id)
    assert row.urgency_delivery == expected and row.slack_notified_at is None
    assert row.crm_id == "1234" and "private" not in row.last_error
    assert worker.claim_next_inquiry() is None
    http_stub.assert_called_once()
    if expected == "scheduled":
        assert row.status == "pending" and row.retry_count == 1
        http_stub.side_effect = None
        http_stub.return_value = httpx.Response(200, text="ok")
        db.change(id, next_retry_at=PAST)
        final = run(db, id)
        assert final.status == "completed" and final.urgency_delivery == "sent"
        assert final.slack_notified_at and http_stub.call_count == 2
    else:
        assert row.status == "needs_review" and row.next_retry_at is None
        if expected == "uncertain":
            assert row.last_error == "Slack delivery uncertain."
            assert act(operator, id, "retry").status_code == 409
            assert act(operator, id, "resolve").status_code == 200
            http_stub.assert_called_once()
    services.analyze.assert_called_once()
    services.crm.assert_called_once()


@pytest.mark.parametrize("review", [False, True])
@pytest.mark.parametrize("failure", ["checkpoint", "crash", "takeover"])
def test_interrupted_slack_delivery(db, services, analysis, monkeypatch, review, failure, caplog):
    analysis.urgency = "high"
    if review:
        services.analyze.side_effect = InquiryAnalysisError("private")
    id = db.add()
    replacement = uuid4()
    original = pipeline._save_progress

    def interrupt(item, **fields):
        if "slack_notified_at" in fields:
            if failure == "checkpoint":
                raise SQLAlchemyError("private checkpoint")
            if failure == "crash":
                raise SystemExit
            db.change(id, processing_token=replacement)
        original(item, **fields)

    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "_save_progress", interrupt)
        if failure == "crash":
            with pytest.raises(SystemExit):
                run(db, id)
        else:
            run(db, id)
    row = db.read(id)
    field = "review_delivery" if review else "urgency_delivery"
    assert getattr(row, field) == "sending" and row.slack_notified_at is None
    if failure == "takeover":
        assert row.processing_token == replacement
    db.change(id, lease_expires_at=PAST)
    recovered = run(db, id, expired=True)
    assert recovered.status == "needs_review" and getattr(recovered, field) == "uncertain"
    assert recovered.last_error == (REASON + FAILED if review else "Slack delivery uncertain.")
    assert "private" not in caplog.text and worker.claim_next_inquiry() is None
    services.analyze.assert_called_once()
    services.slack.assert_called_once()
    assert services.crm.call_count == int(not review)


@pytest.mark.parametrize("failure", ["analysis", "crm"])
@pytest.mark.parametrize("outcome", ["success", "exhausted", "permanent", "uncertain"])
def test_terminal_alert_budget(db, services, failure, outcome, operator):
    if failure == "analysis":
        services.analyze.side_effect = InquiryAnalysisError("private", retryable=True)
        reason = REASON + " Retry limit reached."
    else:
        services.crm.side_effect = crm.CRMError("private")
        reason = CRM
    temporary = slack.SlackError("private", retryable=True)
    final = {
        "success": None, "exhausted": temporary, "permanent": slack.SlackError("private"),
        "uncertain": slack.SlackError("private", retryable=True, uncertain=True),
    }[outcome]
    services.slack.side_effect = [temporary] * 3 + [final]
    id = db.add(retry_count=3)
    for count, delay in enumerate((30, 60, 120), 1):
        row = run(db, id)
        assert row.status == "needs_review" and row.last_error == reason + FAILED
        assert row.review_retry_count == count and row.review_delivery == "scheduled"
        assert row.retry_count == 3 and row.next_retry_at is None
        assert (row.review_next_retry_at - row.updated_at).total_seconds() == pytest.approx(delay, abs=1)
        assert worker.claim_next_inquiry() is None
        assert operator.get("/admin/inquiries").json()["items"][0]["id"] == id
        db.change(id, review_next_retry_at=PAST)
    row = run(db, id)
    assert row.status == "needs_review" and row.review_next_retry_at is None
    assert row.processing_token is None and row.review_retry_count == row.retry_count == 3
    assert row.last_error == reason + ("" if final is None else FAILED)
    assert (row.slack_notified_at is not None) == (outcome == "success")
    state = {"success": "sent", "permanent": "failed"}.get(outcome, outcome)
    detail = operator.get(f"/admin/inquiries/{id}").json()
    assert detail["review_delivery"] == row.review_delivery == state
    assert detail["last_error"] == row.last_error
    assert worker.claim_next_inquiry() is None
    services.analyze.assert_called_once()
    assert services.crm.call_count == int(failure == "crm")
    assert services.slack.call_count == 4
    assert all(call.args[0].endswith(reason) for call in services.slack.call_args_list)


@pytest.mark.parametrize("in_flight", [False, True])
def test_alert_lease_recovery(db, services, operator, in_flight):
    services.crm.side_effect = crm.CRMError("private")
    services.slack.side_effect = slack.SlackError("private", retryable=True)
    id = db.add()
    run(db, id)
    db.change(id, review_next_retry_at=PAST)
    item, abandoned = worker.claim_next_inquiry()
    assert not abandoned and item.status == "needs_review" and worker.claim_next_inquiry() is None
    assert act(operator, id, "resolve").status_code == 409
    assert act(operator, id, "retry").status_code == 409
    if in_flight:
        services.slack.side_effect = SystemExit()
        with pytest.raises(SystemExit):
            pipeline.process_inquiry(item)
    db.change(id, lease_expires_at=PAST)
    owner, abandoned = worker.claim_next_inquiry()
    assert abandoned and owner.processing_token != item.processing_token
    pipeline.process_inquiry(item)
    pipeline.process_inquiry(owner, abandoned=True)
    row = db.read(id)
    assert row.status == "needs_review" and row.last_error == CRM + FAILED
    if in_flight:
        assert row.review_delivery == "uncertain" and row.review_next_retry_at is None
    else:
        assert row.review_delivery == "scheduled" and row.review_retry_count == 2
    assert services.slack.call_count == (2 if in_flight else 1)
    services.analyze.assert_called_once()
    services.crm.assert_called_once()


@pytest.mark.parametrize("operation", ["resolve", "retry"])
def test_operator_supersedes_queued_review_alert(db, services, operator, analysis, operation):
    services.crm.side_effect = crm.CRMError("private")
    services.slack.side_effect = slack.SlackError("private", retryable=True)
    id = db.add()
    run(db, id)
    assert act(operator, id, operation).status_code == 200
    row = db.read(id)
    assert row.review_next_retry_at is None
    assert operator.get(f"/admin/inquiries/{id}/actions").json()["items"][0]["previous_error"] == CRM + FAILED
    if operation == "resolve":
        assert row.status == "resolved" and worker.claim_next_inquiry() is None
    else:
        services.crm.side_effect = None
        assert run(db, id).status == "completed"
        assert services.crm.call_count == 2
    services.slack.assert_called_once()
    services.analyze.assert_called_once()


def test_policy_review_retries_even_with_ordinary_notifications_off(db, services, monkeypatch):
    monkeypatch.setenv("BUSINESS_REVIEW_INTENTS", "support")
    monkeypatch.setenv("BUSINESS_NOTIFICATION_MIN_URGENCY", "off")
    services.slack.side_effect = [slack.SlackError("temporary", retryable=True), None]
    id = db.add()
    row = run(db, id)
    assert row.status == "pending" and row.review_delivery == "scheduled" and row.retry_count == 1
    db.change(id, next_retry_at=PAST)
    row = run(db, id)
    assert row.status == "needs_review" and row.review_delivery == "sent"
    assert row.last_error == "Intent requires review"
    assert services.slack.call_count == 2
    assert services.slack.call_args.args[0].endswith(row.last_error)
    services.analyze.assert_called_once()
    services.crm.assert_not_called()
    monkeypatch.setenv("BUSINESS_REVIEW_INTENTS", "unknown")
    assert worker.claim_next_inquiry() is None


def test_pending_review_uses_new_threshold(db, services, monkeypatch):
    monkeypatch.setenv("BUSINESS_MIN_AI_CONFIDENCE", "0.95")
    services.slack.side_effect = slack.SlackError("temporary", retryable=True)
    id = db.add()
    assert run(db, id).review_delivery == "scheduled"
    db.change(id, next_retry_at=PAST)
    monkeypatch.setenv("BUSINESS_MIN_AI_CONFIDENCE", "0.90")
    row = run(db, id)
    assert row.status == "completed" and row.review_delivery == "cancelled"
    assert row.crm_id == "1234" and row.last_error is None
    services.slack.assert_called_once()
    services.analyze.assert_called_once()


def test_disable_ordinary_alert_after_crm_checkpoint(db, services, analysis, monkeypatch):
    analysis.urgency = "high"
    services.slack.side_effect = slack.SlackError("temporary", retryable=True)
    id = db.add()
    assert run(db, id).urgency_delivery == "scheduled"
    db.change(id, next_retry_at=PAST)
    monkeypatch.setenv("BUSINESS_NOTIFICATION_MIN_URGENCY", "off")
    row = run(db, id)
    assert row.status == "completed" and row.urgency_delivery == "cancelled"
    assert row.crm_id == "1234" and row.slack_notified_at is None
    services.crm.assert_called_once()
    services.slack.assert_called_once()
    services.analyze.assert_called_once()


@pytest.mark.parametrize("state", ["sent", "uncertain"])
def test_policy_change_after_admin_retry_preserves_review_checkpoint(
    db, services, operator, monkeypatch, state,
):
    services.crm.side_effect = crm.CRMError("private")
    if state == "uncertain":
        services.slack.side_effect = slack.SlackError("ambiguous", uncertain=True)
    id = db.add()
    first = run(db, id)
    assert first.review_delivery == state
    monkeypatch.setenv("BUSINESS_REVIEW_INTENTS", "support")
    assert act(operator, id, "retry").status_code == 409
    monkeypatch.setenv("BUSINESS_REVIEW_INTENTS", "unknown")
    assert act(operator, id, "retry").status_code == 200
    monkeypatch.setenv("BUSINESS_REVIEW_INTENTS", "support")
    row = run(db, id)
    assert row.status == "needs_review" and row.last_error == "Intent requires review"
    assert row.review_delivery == state and row.slack_notified_at == first.slack_notified_at
    services.analyze.assert_called_once()
    services.crm.assert_called_once()
    services.slack.assert_called_once()


@pytest.mark.parametrize("state", ["sent", "sending", "uncertain"])
def test_lower_urgency_threshold_never_replays_delivery(db, services, analysis, monkeypatch, state):
    monkeypatch.setenv("BUSINESS_NOTIFICATION_MIN_URGENCY", "low")
    id = db.add(**analysis.model_dump(), crm_id="saved", urgency_delivery=state,
                slack_notified_at=PAST if state == "sent" else None)
    row = run(db, id)
    assert row.crm_id == "saved"
    assert row.status == ("completed" if state == "sent" else "needs_review")
    assert row.urgency_delivery == ("sent" if state == "sent" else "uncertain")
    services.analyze.assert_not_called()
    services.crm.assert_not_called()
    services.slack.assert_not_called()


def test_permissive_policy_cannot_bypass_saved_contact_safety(db, services, analysis, monkeypatch):
    monkeypatch.setenv("BUSINESS_MIN_AI_CONFIDENCE", "0")
    monkeypatch.setenv("BUSINESS_NOTIFICATION_MIN_URGENCY", "off")
    analysis.extracted_data.email = "other@example.com"
    row = run(db, db.add(**analysis.model_dump()))
    assert row.status == "needs_review" and row.review_delivery == "sent"
    assert row.last_error == "Inquiry analysis failed (unverified_contact)."
    services.slack.assert_called_once()
    services.analyze.assert_not_called()
    services.crm.assert_not_called()


@pytest.mark.parametrize("review_first", [True, False])
def test_independent_alerts_across_admin_retry(db, services, analysis, operator, review_first):
    analysis.urgency = "high"
    services.crm.side_effect = [crm.CRMError("private"), "42"]
    id = db.add() if review_first else db.add(urgency_delivery="sent", slack_notified_at=PAST)
    row = run(db, id)
    assert row.review_delivery == "sent" and row.status == "needs_review"
    assert act(operator, id, "retry").status_code == 200
    final = run(db, id)
    assert final.urgency_delivery == final.review_delivery == "sent"
    assert final.crm_id == "42" and final.status == "completed"
    assert services.slack.call_count == (2 if review_first else 1)
    assert services.slack.call_args_list[0].args[0].endswith(CRM)
    if review_first:
        assert services.slack.call_args.args[0].endswith("High urgency")
    services.analyze.assert_called_once()


@pytest.mark.parametrize("review", [False, True])
def test_legacy_timestamp_remains_untyped(db, services, analysis, review):
    analysis.urgency = "high"
    analysis.confidence = 0.5 if review else 0.9
    row = run(db, db.add(slack_notified_at=PAST))
    assert row.status == ("needs_review" if review else "completed")
    assert row.slack_notified_at == PAST and row.review_delivery is row.urgency_delivery is None
    services.slack.assert_not_called()
