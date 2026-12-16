import signal
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app import pipeline, worker
from app.llm import InquiryAnalysisError
from app.models import Inquiry


PAST = datetime(2020, 1, 1, tzinfo=timezone.utc)
FUTURE = datetime(2100, 1, 1, tzinfo=timezone.utc)


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_shutdown_finishes_current_attempt_without_claiming_more(monkeypatch, signum):
    handlers = {}
    inquiry = object()
    claim = Mock(side_effect=[(inquiry, False)])
    finished = []

    def process(item, *, abandoned):
        handlers[signum](signum, None)
        finished.append((item, abandoned))

    monkeypatch.setattr(worker.signal, "signal", handlers.__setitem__)
    monkeypatch.setattr(worker, "claim_next_inquiry", claim)
    monkeypatch.setattr(worker, "process_inquiry", process)
    worker.main()

    assert finished == [(inquiry, False)]
    claim.assert_called_once_with()


def test_worker_continues_after_failure_and_waits_only_when_idle(db, services, analysis, monkeypatch):
    first = db.add(created_at=PAST)
    second = db.add()
    services.analyze.side_effect = [InquiryAnalysisError("temporary", retryable=True), analysis]
    stop = Mock()
    stop.is_set.side_effect = [False, False, False, True]
    monkeypatch.setattr(worker, "Event", lambda: stop)
    monkeypatch.setattr(worker.signal, "signal", Mock())

    worker.main()

    assert db.read(first).status == "pending" and db.read(first).retry_count == 1
    assert db.read(second).status == "completed"
    stop.wait.assert_called_once_with(5)


def test_oldest_due_first_with_id_tiebreaker(db):
    db.add(created_at=PAST, next_retry_at=FUTURE)
    newer = db.add()
    first = db.add(created_at=PAST, next_retry_at=PAST)
    second = db.add(created_at=PAST)
    for expected in (first, second, newer):
        item, abandoned = worker.claim_next_inquiry()
        assert item.id == expected and not abandoned
        saved = db.read(expected)
        assert saved.status == "processing" and saved.next_retry_at is None
        assert saved.processing_token and saved.processing_token == item.processing_token
        assert (saved.lease_expires_at - saved.updated_at).total_seconds() == pytest.approx(300, abs=1)
    assert worker.claim_next_inquiry() is None


def test_future_retry_becomes_eligible_only_when_due(db):
    inquiry_id = db.add(next_retry_at=FUTURE, retry_count=1)
    assert worker.claim_next_inquiry() is None
    assert db.read(inquiry_id).next_retry_at == FUTURE
    db.change(inquiry_id, next_retry_at=func.now())
    item, abandoned = worker.claim_next_inquiry()
    assert item.id == inquiry_id and not abandoned
    assert item.retry_count == 1 and item.next_retry_at is None


def test_skips_locked_oldest_row(db):
    oldest = db.add(created_at=PAST)
    other = db.add()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with db.sessions.begin() as session:
            session.scalar(select(Inquiry).where(Inquiry.id == oldest).with_for_update())
            future = pool.submit(worker.claim_next_inquiry)
            item, _ = future.result(timeout=5)
            assert item.id == other
    assert worker.claim_next_inquiry()[0].id == oldest


def concurrent_claims(count):
    ready = Barrier(count, timeout=10)

    def claim():
        ready.wait()
        return worker.claim_next_inquiry()

    with ThreadPoolExecutor(max_workers=count) as pool:
        futures = [pool.submit(claim) for _ in range(count)]
        return [future.result(timeout=15) for future in futures]


def test_concurrent_workers_claim_each_inquiry_once(db):
    expected = {db.add() for _ in range(5)}
    claims = concurrent_claims(8)
    assert claims.count(None) == 3
    items = [claim[0] for claim in claims if claim is not None]
    assert {item.id for item in items} == expected
    assert len({item.processing_token for item in items}) == len(expected)
    assert all(db.read(item.id).processing_token == item.processing_token for item in items)


@pytest.mark.parametrize("expiry", [PAST, None], ids=["expired", "pre-lease"])
def test_only_one_worker_recovers_abandoned_claim(db, services, expiry):
    token = uuid4()
    inquiry_id = db.add(
        status="processing", processing_token=token, lease_expires_at=expiry, retry_count=1,
    )
    claims = concurrent_claims(5)
    assert claims.count(None) == 4
    item, abandoned = next(claim for claim in claims if claim is not None)
    assert abandoned and item.id == inquiry_id and item.processing_token != token
    pipeline.process_inquiry(item, abandoned=abandoned)
    row = db.read(inquiry_id)
    assert row.status == "pending" and row.retry_count == 2
    assert (row.next_retry_at - row.updated_at).total_seconds() == pytest.approx(60, abs=1)
    assert row.processing_token is None and row.lease_expires_at is None
    assert worker.claim_next_inquiry() is None
    services.analyze.assert_not_called()
    services.crm.assert_not_called()
    services.slack.assert_not_called()


def test_abandonment_exhausts_budget(db, services):
    inquiry_id = db.add(status="processing", lease_expires_at=PAST, retry_count=3)
    item, abandoned = worker.claim_next_inquiry()
    assert abandoned
    pipeline.process_inquiry(item, abandoned=abandoned)
    row = db.read(inquiry_id)
    assert row.status == "needs_review" and "Retry limit reached" in row.last_error
    assert row.next_retry_at is None and row.slack_notified_at is not None
    services.slack.assert_called_once()
    services.analyze.assert_not_called()


def test_live_claim_cannot_be_recovered(db):
    token = uuid4()
    inquiry_id = db.add(status="processing", processing_token=token, lease_expires_at=FUTURE)
    assert worker.claim_next_inquiry() is None
    row = db.read(inquiry_id)
    assert row.processing_token == token and row.lease_expires_at == FUTURE


def test_heartbeat_renews_while_analyzing(db, services, analysis, monkeypatch):
    # Let the real heartbeat thread run exactly one tick during a mocked API call.
    tick = Event()
    renewed = Event()
    intervals = []

    class ControlledStop(Event):
        def wait(self, timeout=None):
            intervals.append(timeout)
            if len(intervals) == 1:
                return not tick.wait(timeout=5)
            renewed.set()
            return super().wait(timeout=5)

    monkeypatch.setattr(pipeline, "Event", ControlledStop)
    inquiry_id = db.add()
    item, _ = worker.claim_next_inquiry()
    snapshots = []

    def analyze(payload):
        db.change(inquiry_id, lease_expires_at=func.now() + timedelta(minutes=1))
        tick.set()
        if renewed.wait(timeout=5):
            snapshots.append(db.read(inquiry_id))
        return analysis

    services.analyze.side_effect = analyze
    pipeline.process_inquiry(item)
    assert intervals == [60, 60]
    assert len(snapshots) == 1, "Heartbeat did not finish during analysis"
    snapshot = snapshots[0]
    assert snapshot.processing_token == item.processing_token
    assert (snapshot.lease_expires_at - snapshot.updated_at).total_seconds() == pytest.approx(300, abs=1)
    assert db.read(inquiry_id).status == "completed"


def test_expired_worker_cannot_renew_or_write_after_takeover(db, services):
    inquiry_id = db.add()
    stale, _ = worker.claim_next_inquiry()
    db.change(inquiry_id, lease_expires_at=PAST)
    with pytest.raises(pipeline.LostClaim):
        pipeline._renew(stale)
    owner, abandoned = worker.claim_next_inquiry()
    assert abandoned and owner.processing_token != stale.processing_token
    with pytest.raises(pipeline.LostClaim):
        pipeline._renew(stale)
    with pytest.raises(pipeline.LostClaim):
        pipeline._save_progress(stale, crm_id="stale")
    with pytest.raises(pipeline.LostClaim):
        pipeline._finish(stale, "completed")
    pipeline.process_inquiry(stale)
    services.analyze.assert_not_called()
    services.crm.assert_not_called()
    services.slack.assert_not_called()
    row = db.read(inquiry_id)
    assert row.processing_token == owner.processing_token
    assert row.lease_expires_at == owner.lease_expires_at
    assert row.status == "processing" and row.crm_id is None


def test_ownership_loss_during_analysis_stops_downstream_calls(db, services, analysis):
    inquiry_id = db.add()
    item, _ = worker.claim_next_inquiry()
    new_token = uuid4()

    def take_over(payload):
        db.change(inquiry_id, processing_token=new_token)
        return analysis

    services.analyze.side_effect = take_over
    pipeline.process_inquiry(item)
    row = db.read(inquiry_id)
    assert row.processing_token == new_token and row.status == "processing"
    assert row.intent is None and row.last_error is None
    services.crm.assert_not_called()
    services.slack.assert_not_called()
