"""
Analytics worker — group `analytics`.

Its own group.id gives it its own copy of every event and its own offsets, so it
can be down for an hour and catch up without affecting the other consumers.
"""

import logging
import uuid
from datetime import UTC, datetime

from confluent_kafka import Message
from sqlalchemy.dialects.postgresql import insert

from app.core.database import SessionLocal
from app.core.logging_config import setup_logging
from app.models.dispatch_event import DispatchEvent
from app.workers.runner import run_consumer

setup_logging()
logger = logging.getLogger("deliveriq.worker")

CONSUMER_GROUP = "analytics"


def handle_event(payload: dict, msg: Message) -> None:
    """Persist one dispatch fact, idempotently.

    A row that conflicts on either unique constraint is skipped:
      event_id             the event was published twice, at different offsets
      (partition, offset)  the same Kafka message was delivered twice; the only
                           protection for old messages, which have no event_id

    It is ONE statement because SELECT-then-INSERT would race a second worker.

    Raising here routes the message to the DLQ.
    """
    event_id = payload.get("event_id")  # absent in messages sent by older versions
    stmt = (
        insert(DispatchEvent)
        .values(
            event_id=uuid.UUID(event_id) if event_id else None,
            order_id=payload["order_id"],
            rider_id=payload["rider_id"],
            dispatched_at=datetime.fromtimestamp(payload["ts"], UTC).replace(
                tzinfo=None
            ),
            recorded_at=datetime.now(UTC).replace(tzinfo=None),
            kafka_partition=msg.partition(),
            kafka_offset=msg.offset(),
        )
        .on_conflict_do_nothing()  # no target: either unique constraint counts
    )

    db = SessionLocal()
    try:
        result = db.execute(stmt)
        db.commit()
        inserted = result.rowcount == 1
    finally:
        db.close()

    logger.info(
        f"[analytics] {'recorded' if inserted else 'DUPLICATE ignored'} "
        f"order {payload['order_id']} "
        f"(partition {msg.partition()}, offset {msg.offset()})"
    )


def main() -> None:
    run_consumer(CONSUMER_GROUP, handle_event)


if __name__ == "__main__":
    main()
