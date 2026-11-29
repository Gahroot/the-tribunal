"""Komendly voice bridge: lead decisions + durable call outcome event log.

Production safety: additive only — two new, empty tables. No existing table
is altered and no data is rewritten.

Revision ID: 20261112_komendly_bridge
Revises: 20261025_revenue_engine
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261112_komendly_bridge"
down_revision = "20261025_revenue_engine"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "komendly_bridge_leads",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("external_id", sa.String(255), nullable=False),
        sa.Column("phone_hash", sa.String(128), nullable=True),
        sa.Column("accepted", sa.Boolean(), nullable=False),
        sa.Column("reason", sa.String(40), nullable=False),
        sa.Column("line_type", sa.String(40), nullable=True),
        sa.Column(
            "contact_id",
            sa.BigInteger(),
            sa.ForeignKey("contacts.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "campaign_contact_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("campaign_contacts.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("external_id"),
    )
    op.create_index(
        "ix_komendly_bridge_leads_workspace_id", "komendly_bridge_leads", ["workspace_id"]
    )
    op.create_index("ix_komendly_bridge_leads_phone_hash", "komendly_bridge_leads", ["phone_hash"])
    op.create_index("ix_komendly_bridge_leads_contact_id", "komendly_bridge_leads", ["contact_id"])
    op.create_index(
        "ix_komendly_bridge_leads_campaign_contact_id",
        "komendly_bridge_leads",
        ["campaign_contact_id"],
    )

    op.create_table(
        "komendly_bridge_events",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("external_id", sa.String(255), nullable=False),
        sa.Column("type", sa.String(40), nullable=False),
        sa.Column("email", sa.Text(), nullable=True),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column("call_id", sa.String(255), nullable=True),
        sa.Column(
            "campaign_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("campaigns.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_komendly_bridge_events_workspace_id", "komendly_bridge_events", ["workspace_id"]
    )
    op.create_index(
        "ix_komendly_bridge_events_external_id", "komendly_bridge_events", ["external_id"]
    )
    op.create_index("ix_komendly_bridge_events_type", "komendly_bridge_events", ["type"])
    op.create_index(
        "ix_komendly_bridge_events_created_at", "komendly_bridge_events", ["created_at"]
    )


def downgrade() -> None:
    op.drop_table("komendly_bridge_events")
    op.drop_table("komendly_bridge_leads")
