"""What a generate recommended, row by row, and what the code found.

Tool Import T.2 (docs/PLAN-tool-import.md, section 5.6): the model's
recommendation for each row of a generated mapping is held by the server,
not by the browser, so that a later slice can check a claim of "accepted
as recommended" against what was actually recommended. One row here per
generate that succeeded: the documents it read (by hash, never their
text), and per mapping row the recommended values, the reasoning, each
citation with what the check found, and the reasons it is held back.

Deployment-wide like baseline_generate_job: no org_id, no RLS. Nothing
reads this table to write a baseline_control, a control state or a score.

Revision ID: 0082_baseline_recommendation
Revises: 0081_coverage_basis_no_assists
Create Date: 2026-12-29
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0082_baseline_recommendation"
down_revision: str | None = "0081_coverage_basis_no_assists"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "baseline_recommendation",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "generate_job_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("baseline_generate_job.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("product_key", sa.String(100), nullable=False),
        sa.Column(
            "product_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("product.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("route", sa.String(40), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        # No foreign key, like audit_log.actor: the record outlives the account.
        sa.Column("run_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("sources", postgresql.JSONB(), nullable=False),
        sa.Column("rows", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("baseline_recommendation")
