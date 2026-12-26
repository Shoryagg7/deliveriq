"""Cancelling an order while dispatch is assigning it.

Whichever side gets the order row first, a CANCELLED order must never leave its
rider BUSY: nothing would free that rider again. Each test forces one of the two
interleavings instead of hoping that threads collide.
"""

import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import text

import app.routers.orders as orders_router
import app.services.dispatch as dispatch
from app.core.exceptions import RiderUnavailable
from app.models.order import Order
from app.models.rider import Rider
from tests.conftest import TestingSessionLocal
from tests.test_orders import _make_order, _make_rider


def _dispatch():
    with TestingSessionLocal() as db:
        return dispatch.pick_next_order(db)


def _state(order_id, rider_id):
    with TestingSessionLocal() as db:
        return db.get(Order, order_id).status, db.get(Rider, rider_id).status


def _wait_until_a_query_is_blocked(timeout=5.0):
    """Return once some session on the test database is waiting for a lock."""
    blocked = text(
        "SELECT count(*) FROM pg_stat_activity "
        "WHERE datname = current_database() AND wait_event_type = 'Lock'"
    )
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with TestingSessionLocal() as db:
            if db.execute(blocked).scalar():
                return
        time.sleep(0.02)
    pytest.fail("the cancel request never waited for dispatch's lock")


def test_dispatch_cannot_take_an_order_that_is_being_cancelled(ops_client, monkeypatch):
    rider_id, order_id = _make_rider(ops_client), _make_order(ops_client)
    real_transition = orders_router.transition
    outcome = []

    def dispatch_in_the_gap(current, target):
        # Runs between cancel's status check and its commit.
        real_transition(current, target)
        try:
            outcome.append(_dispatch())
        except RiderUnavailable:
            outcome.append("skipped")

    monkeypatch.setattr(orders_router, "transition", dispatch_in_the_gap)
    r = ops_client.patch(f"/orders/{order_id}/status", json={"status": "CANCELLED"})

    assert r.status_code == 200
    assert _state(order_id, rider_id) == ("CANCELLED", "AVAILABLE")
    assert outcome == ["skipped"]


def test_cancel_waits_for_dispatch_then_frees_the_rider(ops_client, monkeypatch):
    rider_id, order_id = _make_rider(ops_client), _make_order(ops_client)
    real_select_rider = dispatch.select_rider
    cancels = []

    with ThreadPoolExecutor(max_workers=1) as pool:

        def cancel_while_order_is_locked(*args, **kwargs):
            # Dispatch already holds the order row when it looks for a rider.
            cancels.append(
                pool.submit(
                    ops_client.patch,
                    f"/orders/{order_id}/status",
                    json={"status": "CANCELLED"},
                )
            )
            _wait_until_a_query_is_blocked()
            return real_select_rider(*args, **kwargs)

        monkeypatch.setattr(dispatch, "select_rider", cancel_while_order_is_locked)
        assert _dispatch() == {"order_id": order_id, "rider_id": rider_id}
        assert cancels[0].result(timeout=10).status_code == 200

    assert _state(order_id, rider_id) == ("CANCELLED", "AVAILABLE")
