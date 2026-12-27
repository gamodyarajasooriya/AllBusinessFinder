"""Initial multi-tenant schema for Stage 1 (SQLite / PostgreSQL compatible).

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-27
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0001_initial_schema"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "tenants",
        sa.Column("tenant_id", sa.String(length=64), primary_key=True),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("default_profile_id", sa.String(length=64), nullable=False),
        sa.Column("monthly_budget_usd", sa.Float(), nullable=True),
        sa.Column("monthly_credit_cap", sa.Integer(), nullable=True),
        sa.Column("allowed_strategies_json", sa.Text(), nullable=False),
        sa.Column("share_public_cache", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "jobs",
        sa.Column("job_id", sa.String(length=64), primary_key=True),
        sa.Column("tenant_id", sa.String(length=64), sa.ForeignKey("tenants.tenant_id"), nullable=False),
        sa.Column("profile_id", sa.String(length=64), nullable=False),
        sa.Column("mode", sa.String(length=24), nullable=False),
        sa.Column("strategy", sa.String(length=40), nullable=False),
        sa.Column("filename", sa.String(length=255), nullable=False),
        sa.Column("source_bytes", sa.LargeBinary(), nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("stop_requested", sa.Boolean(), nullable=False),
        sa.Column("stop_reason", sa.Text(), nullable=False),
        sa.Column("total", sa.Integer(), nullable=False),
        sa.Column("completed", sa.Integer(), nullable=False),
        sa.Column("last_activity", sa.Text(), nullable=False),
        sa.Column("active_provider", sa.String(length=64), nullable=False),
        sa.Column("estimated_cost_usd", sa.Float(), nullable=False),
        sa.Column("actual_cost_usd", sa.Float(), nullable=False),
        sa.Column("max_budget_usd", sa.Float(), nullable=True),
        sa.Column("error", sa.Text(), nullable=False),
        sa.Column("meta_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_table(
        "job_results",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("job_id", sa.String(length=64), sa.ForeignKey("jobs.job_id", ondelete="CASCADE"), nullable=False),
        sa.Column("row_index", sa.Integer(), nullable=False),
        sa.Column("row_number", sa.Integer(), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
    )
    op.create_index("ix_job_results_job_id", "job_results", ["job_id"])
    op.create_index("ix_job_results_job_row", "job_results", ["job_id", "row_index"], unique=True)

    op.create_table(
        "cache_entries",
        sa.Column("cache_key", sa.String(length=255), primary_key=True),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("profile_id", sa.String(length=64), nullable=False),
        sa.Column("profile_version", sa.String(length=32), nullable=False),
        sa.Column("strategy", sa.String(length=40), nullable=False),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("requested_fields_hash", sa.String(length=32), nullable=False),
        sa.Column("normalized_query", sa.Text(), nullable=False),
        sa.Column("source_provider", sa.String(length=64), nullable=False),
        sa.Column("policy_type", sa.String(length=40), nullable=False),
        sa.Column("place_id", sa.String(length=255), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_cache_entries_tenant_id", "cache_entries", ["tenant_id"])
    op.create_index("ix_cache_entries_profile_id", "cache_entries", ["profile_id"])
    op.create_index("ix_cache_entries_expires_at", "cache_entries", ["expires_at"])

    op.create_table(
        "domain_cache",
        sa.Column("cache_key", sa.String(length=255), primary_key=True),
        sa.Column("domain", sa.String(length=255), nullable=False),
        sa.Column("requested_fields_hash", sa.String(length=32), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_domain_cache_domain", "domain_cache", ["domain"])
    op.create_index("ix_domain_cache_expires_at", "domain_cache", ["expires_at"])

    op.create_table(
        "api_usage_ledger",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("job_id", sa.String(length=64), nullable=True),
        sa.Column("provider", sa.String(length=64), nullable=False),
        sa.Column("endpoint", sa.String(length=64), nullable=False),
        sa.Column("units", sa.Integer(), nullable=False),
        sa.Column("credits", sa.Integer(), nullable=False),
        sa.Column("est_cost_usd", sa.Float(), nullable=False),
        sa.Column("cache_hit", sa.Boolean(), nullable=False),
        sa.Column("status_code", sa.Integer(), nullable=True),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_api_usage_ledger_tenant_id", "api_usage_ledger", ["tenant_id"])
    op.create_index("ix_api_usage_ledger_job_id", "api_usage_ledger", ["job_id"])
    op.create_index("ix_api_usage_ledger_provider", "api_usage_ledger", ["provider"])
    op.create_index("ix_api_usage_ledger_created_at", "api_usage_ledger", ["created_at"])

    op.create_table(
        "provider_balances",
        sa.Column("provider", sa.String(length=64), primary_key=True),
        sa.Column("starting_balance_credits", sa.Integer(), nullable=True),
        sa.Column("starting_balance_usd", sa.Float(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("provider_balances")
    op.drop_table("api_usage_ledger")
    op.drop_table("domain_cache")
    op.drop_table("cache_entries")
    op.drop_table("job_results")
    op.drop_table("jobs")
    op.drop_table("tenants")
