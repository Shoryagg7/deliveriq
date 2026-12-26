from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import (
    assert_may_change_status,
    get_current_user,
    require_ops,
)
from app.core.enums import OrderStatus, UserRole
from app.core.exceptions import NoPendingOrders, OrderNotFound, RiderUnavailable
from app.core.metrics import dispatch_duration_seconds, dispatch_total
from app.models.order import Order
from app.models.rider import Rider
from app.models.user import User
from app.schemas.order import OrderCreate, OrderResponse
from app.services.dispatch import pick_next_order
from app.services.geohash_service import update_rider_location
from app.services.order_state import transition

router = APIRouter(prefix="/orders", tags=["orders"])


def _visible_orders(query, user: User):
    """Narrow a query to what this caller may see: ops everything, a rider their
    assigned orders, a customer their own.

    A WHERE clause rather than a post-filter, so another customer's rows are never
    loaded at all.
    """
    if user.role == UserRole.OPS.value:
        return query
    if user.role == UserRole.RIDER.value:
        # A rider account with no linked record can see nothing rather than
        # everything: `rider_id IS NULL` would match every unassigned order.
        if user.rider_id is None:
            return query.filter(False)
        return query.filter(Order.rider_id == user.rider_id)
    return query.filter(Order.customer_id == user.id)


@router.post("", response_model=OrderResponse, status_code=201)
def create_order(
    order: OrderCreate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Place an order as the caller. `customer_id` comes from the verified token,
    never the body, or anyone could order under another customer's id."""
    new_order = Order(**order.model_dump(), customer_id=user.id)
    db.add(new_order)
    db.commit()
    db.refresh(new_order)
    return new_order


@router.get("/{order_id}", response_model=OrderResponse)
def get_order(
    order_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """404, not 403, for an order the caller may not see: a 403 would confirm it
    exists and let anyone enumerate order ids."""
    order = _visible_orders(db.query(Order), user).filter(Order.id == order_id).first()
    if not order:
        raise OrderNotFound(f"Order {order_id} not found")
    return order


@router.get("", response_model=list[OrderResponse])
def list_orders(
    status: OrderStatus | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    query = _visible_orders(db.query(Order), user)
    if status:
        query = query.filter(Order.status == status.value)
    return query.all()


@router.post("/dispatch")
def dispatch_order(
    db: Session = Depends(get_db),
    _: User = Depends(require_ops),
):
    """Ops only: a rider could farm assignments and a customer could jump the queue."""
    # Labelled by outcome, because no riders (supply) and no orders (demand) need
    # opposite responses.
    with dispatch_duration_seconds.time():
        try:
            result = pick_next_order(db)
        except NoPendingOrders:
            dispatch_total.labels(outcome="no_pending_orders").inc()
            raise
        except RiderUnavailable:
            dispatch_total.labels(outcome="no_rider_available").inc()
            raise
    dispatch_total.labels(outcome="assigned").inc()
    return {"dispatched": result}


class StatusUpdate(BaseModel):
    status: OrderStatus


@router.patch("/{order_id}/status")
def update_status(
    order_id: int,
    body: StatusUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    # Lock BEFORE checking the status. Without it, dispatch can assign the order
    # between our read and our commit: we cancel it without seeing the rider,
    # who then stays BUSY forever. Unlike dispatch this waits rather than using
    # SKIP LOCKED, because the caller asked for this order and not any order.
    # Lock order is order row, then rider row, the same as pick_next_order.
    order = db.query(Order).filter(Order.id == order_id).with_for_update().first()
    if not order:
        raise OrderNotFound(f"Order {order_id} not found")
    current = OrderStatus(order.status)  # str from DB → enum
    # Two separate guards: may THIS caller make the move, and is the move legal?
    assert_may_change_status(user, order, body.status)
    transition(current, body.status)  # validate; raises InvalidTransition if illegal
    order.status = body.status.value  # type: ignore # enum → str for the DB
    # terminal states free the assigned rider + put them back in the index
    reindex = None
    if body.status in (OrderStatus.DELIVERED, OrderStatus.CANCELLED) and order.rider_id:  # type: ignore
        rider = (
            db.query(Rider).filter(Rider.id == order.rider_id).with_for_update().first()
        )
        if rider:
            rider.status = "AVAILABLE"  # type: ignore
            if body.status == OrderStatus.DELIVERED:
                rider.current_lat = order.drop_lat  # rider is at the drop now
                rider.current_lon = order.drop_lon
            # capture BEFORE commit (attrs expire after); CANCELLED keeps current loc
            reindex = (rider.id, rider.current_lat, rider.current_lon)

    db.commit()

    if reindex:
        update_rider_location(*reindex)  # type: ignore # rider re-enters a geohash cell → selectable

    return {"order_id": order_id, "status": order.status}
