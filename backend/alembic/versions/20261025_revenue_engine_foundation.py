"""Revenue engine foundation: ICPs, funnel events, email suppression, prospect research.

Production safety: three new tables (no rewrite of existing data) plus nullable /
constant-default ``ADD COLUMN`` on ``lead_prospects`` — catalog-only in
Postgres 11+, no backfill.

Revision ID: 20261025_revenue_engine
Revises: 20261007_invite_email_delivery
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261025_revenue_engine"
down_revision = "20261007_invite_email_delivery"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "ideal_customer_profiles",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "mission_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("outbound_missions.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("value_proposition", sa.Text(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column(
            "apollo_filters", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'")
        ),
        sa.Column(
            "scoring_weights", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'")
        ),
        sa.Column("min_fit_score", sa.Integer(), nullable=False, server_default="50"),
        sa.Column("daily_prospect_cap", sa.Integer(), nullable=False, server_default="25"),
        sa.Column(
            "search_cursor", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'")
        ),
        sa.Column(
            "optimization_state",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_ideal_customer_profiles_workspace_id", "ideal_customer_profiles", ["workspace_id"]
    )
    op.create_index(
        "ix_ideal_customer_profiles_mission_id", "ideal_customer_profiles", ["mission_id"]
    )
    op.create_index(
        "ix_icp_workspace_active", "ideal_customer_profiles", ["workspace_id", "is_active"]
    )

    op.add_column(
        "lead_prospects",
        sa.Column(
            "icp_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("ideal_customer_profiles.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index("ix_lead_prospects_icp_id", "lead_prospects", ["icp_id"])
    op.add_column("lead_prospects", sa.Column("fit_score", sa.Integer(), nullable=True))
    op.add_column(
        "lead_prospects",
        sa.Column("research", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'")),
    )
    op.add_column(
        "lead_prospects", sa.Column("researched_at", sa.DateTime(timezone=True), nullable=True)
    )

    op.create_table(
        "revenue_engine_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "icp_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("ideal_customer_profiles.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "prospect_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("lead_prospects.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "contact_id",
            sa.BigInteger(),
            sa.ForeignKey("contacts.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "opportunity_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("opportunities.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "sequence_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("outbound_sequences.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "pending_action_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("pending_actions.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("event_type", sa.String(50), nullable=False),
        sa.Column("step_index", sa.Integer(), nullable=True),
        sa.Column("cost_cents", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("amount", sa.Numeric(12, 2), nullable=True),
        sa.Column("payload", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_rev_events_ws_type_time",
        "revenue_engine_events",
        ["workspace_id", "event_type", "occurred_at"],
    )
    op.create_index("ix_rev_events_prospect", "revenue_engine_events", ["prospect_id"])
    op.create_index("ix_rev_events_opportunity", "revenue_engine_events", ["opportunity_id"])
    op.create_index("ix_rev_events_icp_time", "revenue_engine_events", ["icp_id", "occurred_at"])

    op.create_table(
        "email_suppressions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("email_hash", sa.Text(), nullable=False),
        sa.Column("reason", sa.String(50), nullable=False),
        sa.Column("source", sa.String(100), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("workspace_id", "email_hash", name="uq_email_suppressions_ws_hash"),
    )
    op.create_index("ix_email_suppressions_workspace_id", "email_suppressions", ["workspace_id"])


def downgrade() -> None:
    op.drop_index("ix_email_suppressions_workspace_id", table_name="email_suppressions")
    op.drop_table("email_suppressions")
    op.drop_index("ix_rev_events_icp_time", table_name="revenue_engine_events")
    op.drop_index("ix_rev_events_opportunity", table_name="revenue_engine_events")
    op.drop_index("ix_rev_events_prospect", table_name="revenue_engine_events")
    op.drop_index("ix_rev_events_ws_type_time", table_name="revenue_engine_events")
    op.drop_table("revenue_engine_events")
    op.drop_column("lead_prospects", "researched_at")
    op.drop_column("lead_prospects", "research")
    op.drop_column("lead_prospects", "fit_score")
    op.drop_index("ix_lead_prospects_icp_id", table_name="lead_prospects")
    op.drop_column("lead_prospects", "icp_id")
    op.drop_index("ix_icp_workspace_active", table_name="ideal_customer_profiles")
    op.drop_index("ix_ideal_customer_profiles_mission_id", table_name="ideal_customer_profiles")
    op.drop_index("ix_ideal_customer_profiles_workspace_id", table_name="ideal_customer_profiles")
    op.drop_table("ideal_customer_profiles")
