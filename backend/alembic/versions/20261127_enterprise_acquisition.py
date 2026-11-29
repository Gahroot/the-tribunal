"""Enterprise demo acquisition: accounts, evidence, scorecards, use cases,
stakeholders and EZCODER demo commissions.

Production safety: additive only — six new tables, no changes to existing
tables (contacts, lead_prospects, opportunities and revenue_engine_events are
only referenced by foreign keys). No data is rewritten.

Revision ID: 20261127_enterprise_acq
Revises: 20261112_komendly_sms
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261127_enterprise_acq"
down_revision = "20261112_komendly_sms"
branch_labels = None
depends_on = None

UUID = postgresql.UUID(as_uuid=True)
JSONB = postgresql.JSONB()
TS = sa.DateTime(timezone=True)


def _ws() -> sa.Column:
    return sa.Column(
        "workspace_id", UUID, sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )


def _account(nullable: bool = False) -> sa.Column:
    return sa.Column(
        "account_id",
        UUID,
        sa.ForeignKey("enterprise_accounts.id", ondelete="CASCADE"),
        nullable=nullable,
    )


def _json(name: str, default: str = "'{}'") -> sa.Column:
    return sa.Column(name, JSONB, nullable=False, server_default=sa.text(default))


def _created() -> sa.Column:
    return sa.Column("created_at", TS, nullable=False, server_default=sa.func.now())


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "enterprise_accounts",
        sa.Column("id", UUID, primary_key=True),
        _ws(),
        sa.Column(
            "parent_account_id",
            UUID,
            sa.ForeignKey("enterprise_accounts.id", ondelete="SET NULL"),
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
            UUID,
            sa.ForeignKey("opportunities.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("normalized_name", sa.String(255), nullable=False),
        sa.Column("domain", sa.String(255), nullable=True),
        sa.Column("website_url", sa.String(1024), nullable=True),
        sa.Column("cik", sa.String(10), nullable=True),
        sa.Column("crd", sa.String(20), nullable=True),
        sa.Column("segment", sa.String(50), nullable=False, server_default="other"),
        sa.Column("status", sa.String(30), nullable=False, server_default="discovered"),
        sa.Column("source", sa.String(50), nullable=False, server_default="manual"),
        _json("source_refs", "'[]'"),
        _json("profile"),
        sa.Column("is_current_client", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("is_restricted", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("is_suppressed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("exclusion_reason", sa.String(255), nullable=True),
        sa.Column("paused", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("kill_switch", sa.Boolean(), nullable=False, server_default=sa.false()),
        _json("dossier"),
        sa.Column("dossier_generated_at", TS, nullable=True),
        sa.Column("dossier_model", sa.String(50), nullable=True),
        sa.Column("spent_cents", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("notes", sa.Text(), nullable=True),
        _created(),
        sa.Column("updated_at", TS, nullable=False, server_default=sa.func.now()),
    )
    for name, col in (("domain", "domain"), ("cik", "cik"), ("crd", "crd")):
        op.create_index(
            f"uq_enterprise_accounts_ws_{name}",
            "enterprise_accounts",
            ["workspace_id", col],
            unique=True,
            postgresql_where=sa.text(f"{col} IS NOT NULL"),
        )
    op.create_index(
        "ix_enterprise_accounts_ws_status", "enterprise_accounts", ["workspace_id", "status"]
    )
    op.create_index(
        "ix_enterprise_accounts_ws_name", "enterprise_accounts", ["workspace_id", "normalized_name"]
    )

    op.create_table(
        "enterprise_evidence",
        sa.Column("id", UUID, primary_key=True),
        _ws(),
        _account(),
        sa.Column("kind", sa.String(30), nullable=False),
        sa.Column("category", sa.String(40), nullable=False, server_default="other"),
        sa.Column("claim", sa.Text(), nullable=False),
        sa.Column("source_url", sa.String(1024), nullable=True),
        sa.Column("retrieved_at", TS, nullable=True),
        sa.Column("confidence", sa.Float(), nullable=False, server_default="0.5"),
        sa.Column("excerpt", sa.Text(), nullable=True),
        _created(),
    )
    op.create_index("ix_enterprise_evidence_account", "enterprise_evidence", ["account_id"])

    op.create_table(
        "enterprise_qualifications",
        sa.Column("id", UUID, primary_key=True),
        _ws(),
        _account(),
        _json("dimensions"),
        sa.Column("composite_score", sa.Float(), nullable=False, server_default="0"),
        sa.Column("win_probability", sa.Float(), nullable=False, server_default="0"),
        sa.Column("contract_value_low", sa.Numeric(12, 2), nullable=True),
        sa.Column("contract_value_high", sa.Numeric(12, 2), nullable=True),
        sa.Column("acquisition_cost_cents", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("delivery_cost_cents", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "expected_contribution_cents", sa.BigInteger(), nullable=False, server_default="0"
        ),
        sa.Column("decision", sa.String(20), nullable=False),
        _json("reasons", "'[]'"),
        _json("criteria"),
        sa.Column(
            "overridden_by_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("override_note", sa.Text(), nullable=True),
        _created(),
    )
    op.create_index(
        "ix_enterprise_qual_account_time",
        "enterprise_qualifications",
        ["account_id", "created_at"],
    )

    op.create_table(
        "enterprise_use_cases",
        sa.Column("id", UUID, primary_key=True),
        _ws(),
        _account(),
        sa.Column("key", sa.String(80), nullable=False),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("problem", sa.Text(), nullable=False),
        _json("workflows", "'[]'"),
        _json("personas", "'[]'"),
        sa.Column("annual_value_low", sa.Numeric(14, 2), nullable=False, server_default="0"),
        sa.Column("annual_value_high", sa.Numeric(14, 2), nullable=False, server_default="0"),
        _json("assumptions", "'[]'"),
        _json("value_equation"),
        _json("unknowns", "'[]'"),
        sa.Column("feasibility", sa.Float(), nullable=False, server_default="0.5"),
        sa.Column("score", sa.Float(), nullable=False, server_default="0"),
        sa.Column("selected", sa.Boolean(), nullable=False, server_default=sa.false()),
        _created(),
    )
    op.create_index("ix_enterprise_use_cases_account", "enterprise_use_cases", ["account_id"])

    op.create_table(
        "enterprise_stakeholders",
        sa.Column("id", UUID, primary_key=True),
        _ws(),
        _account(),
        sa.Column(
            "prospect_id",
            UUID,
            sa.ForeignKey("lead_prospects.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "contact_id",
            sa.BigInteger(),
            sa.ForeignKey("contacts.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("title", sa.String(255), nullable=True),
        sa.Column("role", sa.String(30), nullable=False, server_default="unknown"),
        sa.Column("source_url", sa.String(1024), nullable=True),
        sa.Column("confidence", sa.Float(), nullable=False, server_default="0.5"),
        _json("likely_objections", "'[]'"),
        _created(),
    )
    op.create_index("ix_enterprise_stakeholders_account", "enterprise_stakeholders", ["account_id"])

    op.create_table(
        "demo_commissions",
        sa.Column("id", UUID, primary_key=True),
        _ws(),
        _account(),
        sa.Column(
            "use_case_id",
            UUID,
            sa.ForeignKey("enterprise_use_cases.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("state", sa.String(20), nullable=False, server_default="queued"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="3"),
        sa.Column("budget_cents", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cost_cents", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("goal", sa.Text(), nullable=False),
        _json("brief"),
        sa.Column("build_dir", sa.String(1024), nullable=True),
        sa.Column("pid", sa.Integer(), nullable=True),
        sa.Column("log_path", sa.String(1024), nullable=True),
        sa.Column("exit_code", sa.Integer(), nullable=True),
        sa.Column("timeout_seconds", sa.Integer(), nullable=False, server_default="5400"),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("blocked_reason", sa.String(255), nullable=True),
        sa.Column("failure_reason", sa.Text(), nullable=True),
        _json("artifacts"),
        _json("verification"),
        _json("history", "'[]'"),
        sa.Column("verified_at", TS, nullable=True),
        sa.Column(
            "verified_by_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("deployment_provider", sa.String(30), nullable=True),
        sa.Column("deployed_url", sa.String(1024), nullable=True),
        sa.Column("url_verified_at", TS, nullable=True),
        sa.Column("access_passcode_hash", sa.String(128), nullable=True),
        sa.Column("passcode_nonce", sa.String(64), nullable=True),
        sa.Column("expires_at", TS, nullable=True),
        sa.Column("revoked_at", TS, nullable=True),
        sa.Column("revoke_reason", sa.String(255), nullable=True),
        sa.Column("started_at", TS, nullable=True),
        sa.Column("heartbeat_at", TS, nullable=True),
        sa.Column("finished_at", TS, nullable=True),
        _created(),
        sa.Column("updated_at", TS, nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("workspace_id", "idempotency_key", name="uq_demo_commissions_ws_idem"),
    )
    op.create_index("ix_demo_commissions_state", "demo_commissions", ["state"])
    op.create_index("ix_demo_commissions_account", "demo_commissions", ["account_id"])


def downgrade() -> None:
    op.drop_table("demo_commissions")
    op.drop_table("enterprise_stakeholders")
    op.drop_table("enterprise_use_cases")
    op.drop_table("enterprise_qualifications")
    op.drop_table("enterprise_evidence")
    op.drop_table("enterprise_accounts")
