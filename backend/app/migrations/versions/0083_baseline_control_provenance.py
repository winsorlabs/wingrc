"""How each row of a mapping was decided, kept on the row.

Tool Import T.3 (docs/PLAN-tool-import.md, section 5.6): a
baseline_control row says how its classification was arrived at (accepted
in bulk from a recommendation, accepted on its own row, chosen by a
person, or authored in a file), who applied it and when, which
recommendation it was checked against, and the citations it was accepted
with. Version rows are immutable, so this belongs to the version; a later
version copies it forward for a row whose values did not change
(seeds/baselines._seed_product).

Every column is nullable and no existing row is filled in. NULL means
nothing was recorded, which is true of every row written before this
migration: nobody recorded how they were decided, and a default would say
somebody did.

Nothing reads these columns to activate a tool, set a control state or
score. recommendation_id is SET NULL on delete: the citations a row was
accepted with are copied onto it, so the row keeps them.

Revision ID: 0083_baseline_control_provenance
Revises: 0082_baseline_recommendation
Create Date: 2026-12-31
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0083_baseline_control_provenance"
down_revision: str | None = "0082_baseline_recommendation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("baseline_control", sa.Column("decided_how", sa.String(30), nullable=True))
    # No foreign key, like audit_log.actor: the record outlives the account.
    op.add_column(
        "baseline_control", sa.Column("decided_by", postgresql.UUID(as_uuid=True), nullable=True)
    )
    op.add_column(
        "baseline_control", sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "baseline_control",
        sa.Column(
            "recommendation_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "baseline_recommendation.id",
                name="fk_baseline_control_recommendation",
                ondelete="SET NULL",
            ),
            nullable=True,
        ),
    )
    op.add_column(
        "baseline_control", sa.Column("accepted_citations", postgresql.JSONB(), nullable=True)
    )
    op.create_check_constraint(
        "ck_baseline_control_decided_how",
        "baseline_control",
        "decided_how IN ('bulk_accepted', 'accepted_individually', "
        "'chosen_by_person', 'authored_in_file')",
    )
    # provider_satisfies is never accepted in bulk. The apply refuses it
    # with a sentence (baseline_provenance.py); this is the same rule where
    # no code path can get round it.
    op.create_check_constraint(
        "ck_baseline_control_no_bulk_provider_satisfies",
        "baseline_control",
        "NOT (decided_how = 'bulk_accepted' AND classification = 'provider_satisfies')",
    )
    op.create_index(
        "ix_baseline_control_recommendation_id", "baseline_control", ["recommendation_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_baseline_control_recommendation_id", table_name="baseline_control")
    op.drop_constraint(
        "ck_baseline_control_no_bulk_provider_satisfies", "baseline_control", type_="check"
    )
    op.drop_constraint("ck_baseline_control_decided_how", "baseline_control", type_="check")
    op.drop_column("baseline_control", "accepted_citations")
    op.drop_column("baseline_control", "recommendation_id")
    op.drop_column("baseline_control", "decided_at")
    op.drop_column("baseline_control", "decided_by")
    op.drop_column("baseline_control", "decided_how")
