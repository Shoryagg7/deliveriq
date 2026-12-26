"""event_id on dispatch_events

A resent event arrives at a new Kafka offset, so (partition, offset) cannot
recognise it. event_id identifies the dispatch itself.

Revision ID: f3c6e9a25d48
Revises: e2b5d8f14c37
"""

import sqlalchemy as sa

from alembic import op

revision = "f3c6e9a25d48"
down_revision = "e2b5d8f14c37"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Nullable: existing rows keep NULL, because their events never had an id.
    # A unique constraint allows any number of NULLs.
    op.add_column("dispatch_events", sa.Column("event_id", sa.Uuid(), nullable=True))
    op.create_unique_constraint(
        "uq_dispatch_event_event_id", "dispatch_events", ["event_id"]
    )
    # Events still waiting to be sent can get an id now, so a resend of them is
    # recognised too.
    op.execute(
        """
        UPDATE outbox
        SET payload = (
            payload::jsonb || jsonb_build_object('event_id', gen_random_uuid())
        )::text
        WHERE published_at IS NULL
          AND topic = 'order.dispatched'
          AND NOT payload::jsonb ? 'event_id'
        """
    )


def downgrade() -> None:
    # Ids already inside outbox payloads stay: the older consumer ignores them.
    op.drop_constraint("uq_dispatch_event_event_id", "dispatch_events", type_="unique")
    op.drop_column("dispatch_events", "event_id")
