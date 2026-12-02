"""The baseline generate becomes a job the worker runs.

A with-research generate takes longer than any request window (66 s for
the document call alone on live, then 34 s a page), so the request now
stores its inputs, writes a row here and returns, and the worker makes
the model calls (generate_jobs.py; docs/roadmap.md, "Where this is
going: a model call holds no request-handling resource at all").

Deployment-wide like product and product_document: no org_id, no RLS.
The partial unique index is "one open generate per tool": a second one
for the same key while one is queued or running is refused by the
database, so two clicks at once cannot both get through.

Revision ID: 0080_baseline_generate_job
Revises: 0079_msp_role_users_active
Create Date: 2026-12-02
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0080_baseline_generate_job"
down_revision: str | None = "0079_msp_role_users_active"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "baseline_generate_job",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column("product_key", sa.String(100), nullable=False),
        sa.Column(
            "product_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("product.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("params", postgresql.JSONB(), nullable=False),
        sa.Column("inputs", postgresql.JSONB(), nullable=False),
        sa.Column("inputs_deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("partial", postgresql.JSONB(), nullable=True),
        sa.Column("result", postgresql.JSONB(), nullable=True),
        sa.Column("steps_total", sa.Integer(), nullable=False),
        sa.Column("steps_done", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("step_label", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("failed_step", sa.Text(), nullable=True),
        sa.Column("attempts", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column(
            "started_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("user.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("worker_id", sa.String(200), nullable=True),
        sa.Column("cancel_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "queued_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "kind IN ('documents', 'documents_with_research')",
            name="ck_baseline_generate_job_kind",
        ),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled', "
            "'applied', 'discarded', 'replaced', 'expired')",
            name="ck_baseline_generate_job_status",
        ),
    )
    op.create_index(
        "uq_baseline_generate_job_one_open_per_tool",
        "baseline_generate_job",
        ["product_key"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )
    op.create_index(
        "ix_baseline_generate_job_status_queued_at",
        "baseline_generate_job",
        ["status", "queued_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_baseline_generate_job_status_queued_at", "baseline_generate_job")
    op.drop_index("uq_baseline_generate_job_one_open_per_tool", "baseline_generate_job")
    op.drop_table("baseline_generate_job")
