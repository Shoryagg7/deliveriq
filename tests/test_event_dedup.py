"""One dispatch is counted once by analytics, however often its event is sent."""

import time
import uuid

import app.workers.analytics_consumer as analytics
import app.workers.outbox_relay as relay
from app.models.dispatch_event import DispatchEvent
from tests.conftest import TestingSessionLocal
from tests.test_orders import _make_order, _make_rider


class _Message:
    """The two parts of a Kafka message that the handler reads."""

    def __init__(self, offset):
        self._offset = offset

    def partition(self):
        return 0

    def offset(self):
        return self._offset


def _recorded_order_ids():
    with TestingSessionLocal() as db:
        return [e.order_id for e in db.query(DispatchEvent).order_by(DispatchEvent.id)]


def _drain_but_crash_before_marking_published(monkeypatch):
    real_session = relay.SessionLocal

    def session_that_cannot_commit():
        db = real_session()

        def crash():
            raise RuntimeError("relay died before marking the row published")

        db.commit = crash
        return db

    with monkeypatch.context() as m:
        m.setattr(relay, "SessionLocal", session_that_cannot_commit)
        assert relay.drain_once() == 0


def test_event_resent_after_a_relay_crash_is_counted_once(
    ops_client, published_events, monkeypatch
):
    _make_rider(ops_client)
    order_id = _make_order(ops_client)
    ops_client.post("/orders/dispatch")

    _drain_but_crash_before_marking_published(monkeypatch)
    assert relay.drain_once() == 1

    # Kafka holds the event twice, at two different offsets.
    assert len(published_events) == 2
    for offset, event in enumerate(published_events):
        analytics.handle_event(event["payload"], _Message(offset))

    assert _recorded_order_ids() == [order_id]


def test_separate_dispatches_are_both_counted(ops_client, published_events):
    order_ids = []
    for _ in range(2):
        _make_rider(ops_client)
        order_ids.append(_make_order(ops_client))
        ops_client.post("/orders/dispatch")
    relay.drain_once()

    ids = [uuid.UUID(e["payload"]["event_id"]) for e in published_events]
    assert len(set(ids)) == 2
    for offset, event in enumerate(published_events):
        analytics.handle_event(event["payload"], _Message(offset))

    assert _recorded_order_ids() == order_ids


def test_messages_from_before_event_id_are_still_recorded():
    """No event_id: distinct offsets are both kept, a redelivered offset is not."""
    for order_id, offset in [(1, 0), (2, 1), (2, 1)]:
        old = {"order_id": order_id, "rider_id": 7, "ts": time.time()}
        analytics.handle_event(old, _Message(offset))

    assert _recorded_order_ids() == [1, 2]
