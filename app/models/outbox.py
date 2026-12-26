# app/models/outbox.py
from datetime import UTC, datetime

from sqlalchemy import Column, DateTime, Index, Integer, String, Text

from app.core.database import Base


class OutboxEvent(Base):
    """One event, written inside the SAME transaction as the state it describes.

    Publishing to Kafka after the commit could lose the event in a crash between
    the two. As a row, it commits atomically with the order and the rider, and a
    relay publishes it afterwards, delayed by at most the poll interval plus any
    backlog.

    The relay may publish a row twice if it dies before marking it. Both copies
    carry the event_id stored in `payload`, which analytics deduplicates on. The
    audit and notification consumers do not deduplicate.
    """

    __tablename__ = "outbox"

    id = Column(Integer, primary_key=True, index=True)
    topic = Column(String, nullable=False)
    # Kafka partition key. Same key -> same partition -> per-key ordering.
    key = Column(String, nullable=True)
    payload = Column(Text, nullable=False)  # JSON, serialised at write time
    created_at = Column(DateTime, default=lambda: datetime.now(UTC), nullable=False)
    # NULL until the broker has acked it. This column IS the queue.
    published_at = Column(DateTime, nullable=True)
    attempts = Column(Integer, default=0, nullable=False)

    __table_args__ = (
        # Partial index: the relay only ever asks for unpublished rows, so
        # indexing the published ones would grow forever for no reader.
        Index(
            "ix_outbox_unpublished",
            "created_at",
            postgresql_where=published_at.is_(None),
        ),
    )
