import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from math import ceil
from threading import Barrier, Lock
from time import perf_counter

import httpx
import httpx2
import pytest
from fastapi.testclient import TestClient
from openai import OpenAI
from sqlalchemy import func, select

from app import llm, main, pipeline, worker
from app.init_db import initialize
from app.models import Inquiry, InquiryAction


INTAKE = "/webhooks/inquiries"
INTAKE_KEY = "synthetic-workload-intake-secret-key"
ADMIN_KEY = "synthetic-workload-admin-secret-key"


@pytest.mark.parametrize("admin", [False, True], ids=["nested-sender", "operator-reason"])
def test_ambiguous_json_rejected_before_persistence(db, monkeypatch, caplog, admin):
    monkeypatch.setenv("WEBHOOK_API_KEY", INTAKE_KEY)
    monkeypatch.setenv("ADMIN_API_KEY", ADMIN_KEY)
    if admin:
        id = db.add(status="needs_review")
        path = f"/admin/inquiries/{id}/resolve"
        body = br'{"reason":"private original","reason":"replacement"}'
        headers = {"X-Admin-API-Key": ADMIN_KEY}
    else:
        path = INTAKE
        body = (br'{"source":"form","external_id":"one","raw_payload":{"message":"Help",'
                br'"sender":{"email":"private@example.com","em\u0061il":"other@example.com"}}}')
        headers = {"X-API-Key": INTAKE_KEY}
    with TestClient(main.app) as client:
        response = client.post(path, content=body, headers={**headers, "Content-Type": "application/json"})
    assert response.status_code == 422
    assert "private" not in response.text + caplog.text
    with db.sessions() as session:
        assert session.scalar(select(InquiryAction.id)) is None
        if admin:
            assert session.get(Inquiry, id).status == "needs_review"
        else:
            assert session.scalar(select(Inquiry.id)) is None


def submit_burst(client, db):
    # Five independent arrivals and one concurrent redelivery per group.
    submissions = []
    for start in range(0, 100, 5):
        submissions.extend([start, *range(start, start + 5)])

    def submit(n):
        prompt = {0: "Urgent: cannot sign in.", 1: "Could you explain this?"}.get(n % 10, "I need help signing in.")
        payload = {"message": prompt, "email": f"sender{n}@example.com"}
        body = {"source": "support-form", "external_id": str(n), "raw_payload": payload}
        started = perf_counter()
        response = client.post(INTAKE, headers={"X-API-Key": INTAKE_KEY}, json=body)
        elapsed = (perf_counter() - started) * 1000
        assert response.status_code in (200, 201), (n, response.status_code)
        result = response.json()
        assert result["external_id"] == str(n) and result["raw_payload"] == payload
        return n, result["id"], response.status_code, elapsed

    with ThreadPoolExecutor(max_workers=8) as pool:
        start = perf_counter()
        results = list(pool.map(submit, submissions))
        duration = perf_counter() - start

    assert Counter(status for _, _, status, _ in results) == {201: 100, 200: 20}
    winners = {n: id for n, id, status, _ in results if status == 201}
    assert set(winners) == set(range(100)) and len(set(winners.values())) == 100
    assert all(winners[n] == id for n, id, _, _ in results)
    with db.sessions() as session:
        rows = session.scalars(select(Inquiry)).all()
        assert len(rows) == 100
        assert all(row.status == "pending" and row.id == winners[int(row.external_id)] for row in rows)

    times = sorted(r[3] for r in results)
    percentiles = {f"p{p}": round(times[ceil(p * len(times) / 100) - 1], 2) for p in (50, 95, 99, 100)}
    print(f"Intake: 120 requests (100 created, 20 duplicates), {duration:.3f}s, "
          f"{120 / duration:.2f} requests/s, {100 / duration:.2f} unique/s, ms {percentiles}")
    return winners


class InterruptedCreate(BaseException):
    """Stop a single claim after the mock CRM accepts the write."""


@pytest.fixture
def providers(monkeypatch, http_stub, analysis, request):
    """Run the real SDK and clients with in-memory transports only."""
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-openai")
    monkeypatch.setenv("HUBSPOT_ACCESS_TOKEN", "synthetic-hubspot")
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.slack.com/services/TEST/TEAM/workload")
    calls = Counter()
    contacts = {}
    alerts = []
    lock = Lock()
    overlap = Barrier(request.param, timeout=20)

    def model(request):
        body = json.loads(request.content)
        fields = json.loads(body["input"][0]["content"])
        with lock:
            calls["analysis"] += 1
            first_wave = calls["analysis"] <= overlap.parties
        if first_wave:
            overlap.wait()  # The burst requires four simultaneous claims. The demo runs serially.
        data = analysis.model_dump()
        data["extracted_data"] = dict.fromkeys(data["extracted_data"])
        data["extracted_data"]["email"] = fields["email"]
        if fields["message"].startswith("Urgent"):
            data["urgency"] = "high"
        if fields["message"].startswith("Could"):
            data["confidence"] = 0.5
        if fields["message"].startswith("Win"):
            data.update(intent="spam", draft_reply="")
        return httpx2.Response(200, json={
            "id": "resp_demo", "object": "response", "created_at": 1700000000,
            "model": body["model"], "status": "completed", "error": None,
            "output": [{"id": "msg_demo", "type": "message", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "annotations": [], "text": json.dumps(data)}]}],
        })

    def provider(request):
        with lock:
            if request.url.host == "hooks.slack.com":
                alerts.append(json.loads(request.content)["text"])
                return httpx.Response(200, text="ok")
            assert request.url.host == "api.hubapi.com"
            calls[request.method] += 1
            if request.method == "GET":
                email = request.url.path.rsplit("/", 1)[1]
                if email not in contacts:
                    return httpx.Response(404)
            else:
                email = json.loads(request.content)["properties"]["email"]
                if request.method == "POST":
                    assert email not in contacts
                    contacts[email] = str(len(contacts) + 1000)
                    if email == "sender0@example.com":
                        raise InterruptedCreate
                else:
                    assert request.method == "PATCH" and request.url.path.endswith("/" + contacts[email])
            return httpx.Response(200, json={"id": contacts[email]})

    monkeypatch.setattr(llm, "OpenAI", lambda **kw: OpenAI(
        **kw, http_client=httpx2.Client(transport=httpx2.MockTransport(model)),
    ))
    http_stub.side_effect = provider
    return calls, contacts, alerts


def claim_round(pool):
    start = Barrier(4, timeout=20)

    def drain(_):
        start.wait()
        ids = []
        while claim := worker.claim_next_inquiry():
            item, abandoned = claim
            ids.append(item.id)
            try:
                pipeline.process_inquiry(item, abandoned=abandoned)
            except InterruptedCreate:
                assert item.external_id == "0"
        return ids

    return [id for batch in pool.map(drain, range(4)) for id in batch]


def verify_deliveries(db, winners, providers, analysis):
    calls, contacts, alerts = providers
    assert calls == {"analysis": 100, "GET": 91, "POST": 90, "PATCH": 1}
    assert len(contacts) == 90 and len(alerts) == 20
    with db.sessions() as session:
        rows = session.scalars(select(Inquiry)).all()
        assert Counter(row.status for row in rows) == {"completed": 90, "needs_review": 10}
        for row in rows:
            kind = int(row.external_id) % 10
            assert row.processing_token is None and row.lease_expires_at is None
            assert row.draft_reply == analysis.draft_reply and row.intent == "support"
            assert row.extracted_data["email"] == row.raw_payload["email"]
            assert row.crm_id == contacts.get(row.raw_payload["email"])
            if kind == 1:
                assert row.status == "needs_review" and row.last_error == "Low confidence"
                assert row.review_delivery == "sent" and row.crm_id is None
            else:
                assert row.status == "completed" and row.crm_id
            if kind == 0:
                assert row.urgency_delivery == "sent"
            assert bool(row.slack_notified_at) == (kind in (0, 1))
    expected = {f"Inquiry ID: {id}": "Low confidence" if n % 10 else "High urgency"
                for n, id in winners.items() if n % 10 in (0, 1)}
    assert {msg.splitlines()[0]: msg.split("Reason: ")[1] for msg in alerts} == expected
    assert all("@example.com" not in msg and analysis.draft_reply not in msg for msg in alerts)


def resolve_review(client, db, winners):
    headers = {"X-Admin-API-Key": ADMIN_KEY}
    path = "/admin/inquiries"
    queue = client.get(path, headers=headers).json()["items"]
    assert {row["id"] for row in queue} == {winners[n] for n in range(1, 100, 10)}
    review = f"{path}/{winners[1]}"
    result = client.post(review + "/resolve", headers=headers, json={"reason": "Reviewed manually"})
    assert result.status_code == 200 and db.read(winners[1]).status == "resolved"
    assert client.get(review + "/actions", headers=headers).json()["items"] == [result.json()]
    assert worker.claim_next_inquiry() is None


@pytest.mark.parametrize("providers", [4], indirect=True)
def test_concurrent_workload_and_recovery(db, monkeypatch, analysis, providers):
    with db.sessions.begin() as session:
        initialize(session.connection())
    monkeypatch.setenv("WEBHOOK_API_KEY", INTAKE_KEY)
    monkeypatch.setenv("ADMIN_API_KEY", ADMIN_KEY)
    with TestClient(main.app) as client, ThreadPoolExecutor(max_workers=4) as pool:
        winners = submit_burst(client, db)
        started = perf_counter()
        assert sorted(claim_round(pool)) == sorted(winners.values())
        lost = winners[0]
        interrupted = db.read(lost)
        assert interrupted.status == "processing" and interrupted.crm_id is None
        assert interrupted.draft_reply == analysis.draft_reply and interrupted.slack_notified_at is None

        # Compete for one expired lease, then one due retry without a real backoff wait.
        db.change(lost, lease_expires_at=func.now())
        assert claim_round(pool) == [lost]
        pending = db.read(lost)
        assert pending.status == "pending" and pending.retry_count == 1 and pending.next_retry_at
        db.change(lost, next_retry_at=func.now())
        assert claim_round(pool) == [lost]
        elapsed = perf_counter() - started

        verify_deliveries(db, winners, providers, analysis)
        resolve_review(client, db, winners)
        print(f"Four claim loops: 100 inquiries in {elapsed:.3f}s, {100 / elapsed:.2f} inquiries/s "
              "(mocked providers, one simulated interruption and accelerated recovery)")


@pytest.mark.parametrize("providers", [1], indirect=True)
def test_acceptance_demo(db, monkeypatch, providers, http_stub):
    """Exercise each handoff scenario through the API, worker claims and real client code."""
    monkeypatch.setenv("WEBHOOK_API_KEY", INTAKE_KEY)
    monkeypatch.setenv("ADMIN_API_KEY", ADMIN_KEY)
    headers = {"X-API-Key": INTAKE_KEY}
    admin = {"X-Admin-API-Key": ADMIN_KEY}
    calls, contacts, alerts = providers
    with db.sessions.begin() as session:
        initialize(session.connection())

    def process_next(expected_id):
        item, abandoned = worker.claim_next_inquiry()
        assert item.id == expected_id and not abandoned
        pipeline.process_inquiry(item)
        return db.read(expected_id)

    def submit(case, message):
        body = {"source": "demo", "external_id": case,
                "raw_payload": {"message": message, "email": f"{case}@example.com"}}
        response = client.post(INTAKE, headers=headers, json=body)
        assert response.status_code == 201 and response.json()["status"] == "pending"
        return process_next(response.json()["id"])

    with TestClient(main.app) as client:
        normal = submit("normal", "I need help signing in.")
        assert normal.status == "completed" and normal.intent == "support" and normal.draft_reply
        assert normal.crm_id == contacts["normal@example.com"] and not alerts
        print("Normal | completed, draft saved, CRM synced, no alert")

        duplicate = client.post(INTAKE, headers=headers, json={
            "source": "demo", "external_id": "normal", "raw_payload": {"message": "Replacement"},
        })
        assert duplicate.status_code == 200 and duplicate.json()["id"] == normal.id
        assert duplicate.json()["raw_payload"] == normal.raw_payload
        assert worker.claim_next_inquiry() is None
        print("Duplicate | HTTP 200, original payload retained, no new claim")

        urgent = submit("urgent", "Urgent: account locked.")
        assert urgent.status == "completed" and urgent.crm_id == contacts["urgent@example.com"]
        assert urgent.urgency_delivery == "sent" and alerts[-1].endswith("High urgency")
        print("High urgency | completed, CRM synced, urgency alert sent")

        review = submit("review", "Could you clarify this?")
        assert review.status == "needs_review" and review.crm_id is None
        assert review.review_delivery == "sent" and alerts[-1].endswith("Low confidence")
        path = f"/admin/inquiries/{review.id}"
        result = client.post(path + "/resolve", headers=admin, json={"reason": "Reviewed manually"})
        assert result.status_code == 200 and db.read(review.id).status == "resolved"
        assert client.get(path + "/actions", headers=admin).json()["items"] == [result.json()]
        print("Human review | low confidence, no CRM, review alert sent, resolution recorded")

        spam = submit("spam", "Win a free prize today!")
        assert spam.status == "completed" and spam.intent == "spam" and spam.draft_reply == ""
        assert spam.crm_id is None and len(alerts) == 2
        print("Spam | completed, empty draft, no CRM or alert")

        provider = http_stub.side_effect

        def rate_limit_slack(request):
            if request.url.host == "hooks.slack.com":
                return httpx.Response(429)
            return provider(request)

        http_stub.side_effect = rate_limit_slack
        pending = submit("retry", "Urgent: unable to access support.")
        assert pending.status == "pending" and pending.urgency_delivery == "scheduled"
        assert pending.crm_id == contacts["retry@example.com"] and pending.retry_count == 1
        assert pending.next_retry_at and worker.claim_next_inquiry() is None
        print("Temporary failure | Slack HTTP 429, CRM saved, retry scheduled")

        http_stub.side_effect = provider
        db.change(pending.id, next_retry_at=func.now())
        recovered = process_next(pending.id)
        assert recovered.status == "completed" and recovered.crm_id == pending.crm_id
        assert recovered.urgency_delivery == "sent" and recovered.next_retry_at is None
        assert recovered.last_error is None and len(alerts) == 3
        assert calls == {"analysis": 5, "GET": 3, "POST": 3}
        assert worker.claim_next_inquiry() is None
        print("Recovery | completed, Slack succeeded, no repeated analysis or CRM sync")
