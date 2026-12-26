# app/models/dispatch_event.py
from datetime import UTC, datetime

from sqlalchemy import Column, DateTime, Integer, UniqueConstraint, Uuid

from app.core.database import Base


class DispatchEvent(Base):
    """What the `analytics` consumer group writes: one row per dispatch.

    Delivery is at-least-once, so the write has to be idempotent. Two keys cover
    two kinds of duplicate:
      event_id             the same dispatch published twice (relay crash), which
                           gives two messages at different offsets
      (partition, offset)  the same message redelivered (consumer crash)

    Events sent before event_id existed have only the second protection.
    """

    __tablename__ = "dispatch_events"
    __table_args__ = (
        UniqueConstraint("kafka_partition", "kafka_offset", name="uq_dispatch_event_msg"),
        UniqueConstraint("event_id", name="uq_dispatch_event_event_id"),
    )

    id = Column(Integer, primary_key=True, index=True)
    # NULL for events sent before event_id existed. NULLs never conflict.
    event_id = Column(Uuid, nullable=True)
    order_id = Column(Integer, nullable=False, index=True)
    rider_id = Column(Integer, nullable=False)
    dispatched_at = Column(DateTime, nullable=False)  # producer's ts
    recorded_at = Column(DateTime, default=lambda: datetime.now(UTC))
    # "offset" is a reserved word in Postgres — prefix rather than fight quoting
    kafka_partition = Column(Integer, nullable=False)
    kafka_offset = Column(Integer, nullable=False)
