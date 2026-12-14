from datetime import timedelta
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func

from app import pipeline, worker
from app.crm import CRMError, upsert_contact
from app.llm import InquiryAnalysisError
from app.slack import SlackError


def process(db, inquiry_id):
    claim = worker.claim_next_inquiry()
    assert claim is not None, f"Inquiry {inquiry_id} was not eligible"
    item, abandoned = claim
    assert item.id == inquiry_id and not abandoned
    pipeline.process_inquiry(item)
    row = db.read(inquiry_id)
    assert row.processing_token is None and row.lease_expires_at is None
    if row.status != "pending":
        assert row.next_retry_at is None
    return row


def assert_retry(row, number, seconds):
    assert row.status == "pending"
    assert row.retry_count == number and row.last_error
    assert row.next_retry_at.tzinfo is not None
    assert (row.next_retry_at - row.updated_at).total_seconds() == pytest.approx(seconds, abs=1)
    assert worker.claim_next_inquiry() is None


def make_due(db, inquiry_id):
    db.change(inquiry_id, next_retry_at=func.now() - timedelta(seconds=1))


@pytest.mark.parametrize("intent,urgency,confidence,email,status,sync,reason", [
    ("sales", "medium", 0.7, True, "completed", True, None),
    ("support", "high", 0.9, True, "completed", True, "High urgency"),
    ("billing", "low", 0.9, False, "completed", False, None),
    ("general", "high", 0.9, False, "completed", False, "High urgency"),
    ("support", "high", 0.69, True, "needs_review", False, "Low confidence"),
    ("unknown", "high", 1.0, True, "needs_review", False, "Unknown intent"),
    ("spam", "high", 0.95, True, "completed", False, None),
    ("spam", "high", 0.5, True, "needs_review", False, "Low confidence"),
])
def test_business_rules(db, services, analysis, intent, urgency, confidence, email, status, sync, reason):
    analysis.intent = intent
    analysis.urgency = urgency
    analysis.confidence = confidence
    if intent == "spam":
        analysis.draft_reply = ""
    if not email:
        analysis.extracted_data.email = None

    row = process(db, db.add())
    assert row.status == status
    assert row.last_error == (reason if status == "needs_review" else None)
    assert row.retry_count == 0
    assert row.intent == intent and row.urgency == urgency and row.confidence == confidence
    assert row.draft_reply == analysis.draft_reply
    assert row.extracted_data == analysis.extracted_data.model_dump()
    services.analyze.assert_called_once_with(row.raw_payload)
    assert services.crm.call_count == int(sync)
    assert row.crm_id == ("1234" if sync else None)
    if sync:
        assert services.crm.call_args.args == (analysis.extracted_data,)
    if reason:
        services.slack.assert_called_once_with(
            f"Inquiry ID: {row.id}\nIntent: {intent}\nUrgency: {urgency}\n"
            f"Confidence: {confidence}\nReason: {reason}"
        )
        assert row.slack_notified_at.tzinfo is not None
    else:
        services.slack.assert_not_called()
        assert row.slack_notified_at is None


@pytest.mark.parametrize("intent,confidence", [("support", 0.6), ("unknown", 0.95)])
@pytest.mark.parametrize("exhausted", [False, True], ids=["eventual-success", "exhausted"])
def test_review_alerts_use_bounded_slack_retries(db, services, analysis, intent, confidence, exhausted):
    analysis.intent = intent
    analysis.confidence = confidence
    temporary = SlackError("sensitive failure", retryable=True)
    services.slack.side_effect = [temporary, temporary, temporary, temporary if exhausted else None]
    inquiry_id = db.add()
    for number, seconds in enumerate((30, 60, 120), start=1):
        row = process(db, inquiry_id)
        assert_retry(row, number, seconds)
        assert row.slack_notified_at is None
        assert "sensitive" not in row.last_error
        assert services.slack.call_count == number
        make_due(db, inquiry_id)

    row = process(db, inquiry_id)
    assert row.status == "needs_review" and row.retry_count == 3
    if exhausted:
        assert "Retry limit reached" in row.last_error
        assert row.slack_notified_at is None
    else:
        assert row.last_error == ("Low confidence" if confidence < 0.7 else "Unknown intent")
        assert row.slack_notified_at is not None
    assert services.slack.call_count == 4
    services.analyze.assert_called_once()
    services.crm.assert_not_called()
    assert worker.claim_next_inquiry() is None


@pytest.mark.parametrize("service,error", [
    ("analyze", InquiryAnalysisError), ("crm", CRMError), ("slack", SlackError),
])
@pytest.mark.parametrize("exhausted", [False, True], ids=["permanent", "exhausted"])
def test_terminal_failures_cannot_restart_processing(db, services, analysis, service, error, exhausted, caplog):
    analysis.urgency = "high"
    count = 3 if exhausted else 0
    if service != "slack":
        services.slack.side_effect = SlackError("private alert failure", retryable=True)
    getattr(services, service).side_effect = error("private exception", retryable=exhausted)
    row = process(db, db.add(retry_count=count))

    assert row.status == "needs_review" and row.retry_count == count
    assert row.last_error and "private" not in row.last_error + caplog.text
    assert ("Retry limit reached" in row.last_error) is exhausted
    assert row.slack_notified_at is None
    assert row.intent == (None if service == "analyze" else "support")
    assert row.crm_id == ("1234" if service == "slack" else None)
    services.slack.assert_called_once()
    assert "private" not in services.slack.call_args.args[0]
    assert worker.claim_next_inquiry() is None


def test_resumes_after_crm_then_slack_failure(db, services, analysis, test_engine):
    analysis.urgency = "high"
    inquiry_id = db.add()
    observed = []

    def sync(contact, **kwargs):
        observed.append(test_engine.pool.checkedout())
        observed.append(db.read(inquiry_id).extracted_data)
        if services.crm.call_count == 1:
            raise CRMError("temporary", retryable=True)
        return "contact-42"

    def notify(message):
        observed.append(test_engine.pool.checkedout())
        observed.append(db.read(inquiry_id).crm_id)
        if services.slack.call_count == 1:
            raise SlackError("temporary", retryable=True)

    services.crm.side_effect = sync
    services.slack.side_effect = notify
    first = process(db, inquiry_id)
    assert_retry(first, 1, 30)
    assert first.draft_reply == analysis.draft_reply and first.crm_id is None
    services.slack.assert_not_called()
    make_due(db, inquiry_id)
    second = process(db, inquiry_id)
    assert_retry(second, 2, 60)
    assert second.crm_id == "contact-42" and second.slack_notified_at is None
    make_due(db, inquiry_id)
    final = process(db, inquiry_id)

    assert final.status == "completed" and final.last_error is None
    assert final.crm_id == "contact-42" and final.slack_notified_at is not None
    assert observed == [0, first.extracted_data, 0, first.extracted_data, 0, "contact-42", 0, "contact-42"]
    assert (services.analyze.call_count, services.crm.call_count, services.slack.call_count) == (1, 2, 2)


def test_crash_after_slack_checkpoint_does_not_repeat_delivery(db, services, analysis, monkeypatch):
    analysis.urgency = "high"
    inquiry_id = db.add()

    def simulate_crash(*args):
        raise SystemExit("interrupted before final status")

    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "_finish", simulate_crash)
        with pytest.raises(SystemExit, match="interrupted"):
            process(db, inquiry_id)

    checkpoint = db.read(inquiry_id)
    assert checkpoint.status == "processing" and checkpoint.slack_notified_at is not None
    db.change(inquiry_id, lease_expires_at=func.now() - timedelta(seconds=1))
    item, abandoned = worker.claim_next_inquiry()
    assert abandoned and item.id == inquiry_id
    pipeline.process_inquiry(item, abandoned=abandoned)
    assert_retry(db.read(inquiry_id), 1, 30)
    make_due(db, inquiry_id)
    final = process(db, inquiry_id)
    assert final.status == "completed" and final.last_error is None
    assert final.slack_notified_at == checkpoint.slack_notified_at
    services.analyze.assert_called_once()
    services.crm.assert_called_once()
    services.slack.assert_called_once()


def test_invalid_saved_analysis_is_replaced(db, services, analysis):
    fields = analysis.model_dump() | {"confidence": 1.2}
    row = process(db, db.add(**fields))
    services.analyze.assert_called_once()
    assert row.status == "completed" and row.confidence == analysis.confidence


def test_ownership_loss_between_hubspot_requests_prevents_writes(
    db, services, analysis, http_stub, monkeypatch
):
    monkeypatch.setenv("HUBSPOT_ACCESS_TOKEN", "synthetic-token")
    monkeypatch.setattr(pipeline, "upsert_contact", upsert_contact)
    analysis.urgency = "high"
    inquiry_id = db.add(**analysis.model_dump())
    item, _ = worker.claim_next_inquiry()
    new_token = uuid4()

    def lose_claim(request):
        db.change(inquiry_id, processing_token=new_token)
        return httpx.Response(404)

    http_stub.side_effect = lose_claim
    pipeline.process_inquiry(item)
    http_stub.assert_called_once()
    assert http_stub.call_args.args[0].method == "GET"
    row = db.read(inquiry_id)
    assert row.processing_token == new_token and row.status == "processing"
    assert row.crm_id is None and row.last_error is None
    services.analyze.assert_not_called()
    services.slack.assert_not_called()


def test_internal_failure_keeps_analysis_and_sanitizes_errors(db, services, analysis, caplog):
    services.crm.side_effect = RuntimeError("private exception")
    row = process(db, db.add())
    assert row.status == "failed" and row.last_error
    assert row.extracted_data == analysis.extracted_data.model_dump()
    assert "private exception" not in row.last_error + caplog.text
    services.slack.assert_not_called()
