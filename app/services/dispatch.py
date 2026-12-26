# app/services/dispatch.py
import json
import time
import uuid

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.enums import OrderStatus, Topic
from app.core.exceptions import NoPendingOrders, RiderUnavailable
from app.models.order import Order
from app.models.outbox import OutboxEvent
from app.models.rider import Rider
from app.services.geohash_service import (
    record_rider_assignment,
    remove_rider_from_index,
    select_rider,
)
from app.services.order_state import transition

AGING_WEIGHT = 10  # priority points per minute waited — tune this
MAX_ORDERS_SCANNED = 20

# How many orders one dispatch call tries before giving up. Unbounded, a backlog
# with no free riders was scanned in full just to answer 409: 1,730 orders and a
# p99 of 11s in a load test, holding row locks throughout. The cost is a rare
# false 409 when the only free rider suits an order further down; callers retry.


# priority = value + minutes_waited * AGING_WEIGHT, expressed in SQL.
# created_at is stored as naive UTC, so now() is converted to match. Mixing in a
# tz-aware value would silently shift every age by the server's UTC offset.
_PRIORITY = Order.value + (
    func.extract("epoch", func.timezone("UTC", func.now()) - Order.created_at)
    / 60.0
) * AGING_WEIGHT


def _claim_best_order(db: Session, skip_ids: set[int]):
    """Lock the highest-priority claimable PENDING order, or return None.

    Postgres sorts ALL pending orders on every call. The priority depends on
    now(), so no index can hold it, and the cost grows with the backlog. LIMIT 1
    bounds what is returned and locked, not what is sorted.

    SKIP LOCKED makes a contested dispatch take the next order instead of
    queueing behind another replica's lock.
    """
    q = db.query(Order).filter(Order.status == OrderStatus.PENDING.value)
    if skip_ids:
        # Orders already tried this call — we hold their locks and found them no
        # rider, so re-selecting them would spin forever.
        q = q.filter(Order.id.notin_(skip_ids))
    return (
        q.order_by(_PRIORITY.desc())
        .limit(1)
        .with_for_update(skip_locked=True)
        .first()
    )


def pick_next_order(db: Session):
    if (
        db.query(Order.id)
        .filter(Order.status == OrderStatus.PENDING.value)
        .first()
        is None
    ):
        raise NoPendingOrders("No pending orders to dispatch")

    # Walk orders best-first; CLAIM everything before MUTATING anything.
    exhausted: set[int] = set()
    while len(exhausted) < MAX_ORDERS_SCANNED:
        # CLAIM 1 — the order row (exclusive until commit)
        winner = _claim_best_order(db, exhausted)
        if winner is None:
            break  # nothing left we can claim

        order_id = winner.id

        # CLAIM 2 — a rider. Losing a rider must NOT lose the order: on a
        # failed claim (contested by another instance, or stale index entry),
        # exclude that rider and re-select the next-best for THIS order.
        tried: set[int] = set()
        rider = None
        while True:
            rider_id = select_rider(
                winner.pickup_lat, #type: ignore
                winner.pickup_lon, #type: ignore
                exclude=tried,  # type: ignore
            )
            if rider_id is None:
                break  # band exhausted — genuinely nobody for this order

            rider = (
                db.query(Rider)
                .filter(
                    Rider.id == rider_id,
                    Rider.status == "AVAILABLE",
                )
                .with_for_update(skip_locked=True)
                .first()
            )
            if rider is not None:
                break  # rider row locked — exclusively ours until commit
            tried.add(rider_id)  # claim lost — next-best rider, same order

        if rider is None:
            # No claimable rider for THIS order. Mark it so the next iteration
            # doesn't re-select the same row (we still hold its lock) and move
            # on — nothing has been mutated.
            exhausted.add(order_id)
            continue

        # BOTH rows are exclusively ours — only NOW do we mutate
        current = OrderStatus(winner.status)
        transition(current, OrderStatus.ASSIGNED)
        winner.status = OrderStatus.ASSIGNED.value  # type: ignore
        winner.rider_id = rider_id  # type: ignore
        rider.status = "BUSY"  # type: ignore

        # Write the event as a row in THIS transaction. Publishing to Kafka after
        # the commit could lose it in a crash between the two. The relay sends it
        # later and may send it twice; analytics drops the copy by event_id.
        db.add(
            OutboxEvent(
                topic=Topic.ORDER_DISPATCHED.value,
                key=str(order_id),
                payload=json.dumps(
                    {
                        # Created here, not in the relay: a resend must carry
                        # the SAME id for analytics to recognise it.
                        "event_id": str(uuid.uuid4()),
                        "order_id": order_id,
                        "rider_id": rider_id,
                        "ts": time.time(),
                    }
                ),
            )
        )

        db.commit()  # order + rider + event, atomically

        # Redis catch-up AFTER commit only. Redis is derived state and
        # rebuildable, so it does not belong in the outbox.
        remove_rider_from_index(rider_id)
        record_rider_assignment(rider_id)
        return {"order_id": order_id, "rider_id": rider_id}

    raise RiderUnavailable("Orders are pending but no rider is available nearby")
