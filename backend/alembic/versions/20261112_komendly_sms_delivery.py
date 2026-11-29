"""Komendly bridge v1.1: text delivery columns.

Production safety: additive only — nullable columns plus one index on the
(small) komendly_bridge tables. No data is rewritten.

Revision ID: 20261112_komendly_sms
Revises: 20261112_komendly_bridge
"""

import sqlalchemy as sa

from alembic import op

revision = "20261112_komendly_sms"
down_revision = "20261112_komendly_bridge"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("komendly_bridge_events", sa.Column("delivery", sa.String(10), nullable=True))
    op.add_column("komendly_bridge_events", sa.Column("sms_phone", sa.Text(), nullable=True))
    op.add_column(
        "komendly_bridge_events", sa.Column("sms_phone_hash", sa.String(128), nullable=True)
    )
    op.create_index(
        "ix_komendly_bridge_events_sms_phone_hash",
        "komendly_bridge_events",
        ["sms_phone_hash"],
    )
    op.add_column("komendly_bridge_leads", sa.Column("sms_sends", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("komendly_bridge_leads", "sms_sends")
    op.drop_index("ix_komendly_bridge_events_sms_phone_hash", table_name="komendly_bridge_events")
    op.drop_column("komendly_bridge_events", "sms_phone_hash")
    op.drop_column("komendly_bridge_events", "sms_phone")
    op.drop_column("komendly_bridge_events", "delivery")
