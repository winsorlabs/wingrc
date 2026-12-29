"""coverage_basis loses `assists`; its rows become `customer_system`.

Jarrod, 2026-12-03 (recorded 2026-12-29). `assists` was credited exactly
like `customer_system` at activation: the same status, responsibility,
evidence tasks and CRM line. So it read as a weaker claim while asserting
an identical one, in a document an assessor reads. CMMC scores an
objective MET or NOT MET (32 CFR 170.24), so "partial coverage" has
nowhere to land in the score however it is worded.

**The mapping changes no score and no claim**, because the two values
were treated alike; that is the argument for the removal. "This tool
helps but does not satisfy the objective" belongs in the row's Note and
Provider contribution, which a practitioner reads, not in an enum that
feeds scoring.

What was labelled `assists` stays findable: one `audit_log` row per
baseline version that held such rows, naming the controls. The rows of a
version are otherwise never edited (roadmap item P), and this edit moves
nothing they do.

The count is printed, so the backend's log at its start says how many
were mapped.

Revision ID: 0081_coverage_basis_no_assists
Revises: 0080_baseline_generate_job
Create Date: 2026-12-29
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0081_coverage_basis_no_assists"
down_revision: str | None = "0080_baseline_generate_job"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CK = "ck_baseline_control_coverage_basis"


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text("""
        INSERT INTO audit_log
            (id, actor, actor_type, action, entity_type, entity_id,
             before_value, after_value, context)
        SELECT gen_random_uuid(), 'migration:0081', 'system',
               'baseline.coverage_basis.assists_removed',
               'product_baseline_version', bc.baseline_version_id,
               jsonb_build_object('coverage_basis', 'assists'),
               jsonb_build_object('coverage_basis', 'customer_system'),
               jsonb_build_object(
                   'via', 'migration',
                   'rows', count(*),
                   'controls', jsonb_agg(c.control_id ORDER BY c.control_id),
                   'why', 'assists was credited exactly like customer_system; '
                          'the mapping changes no score and no claim')
        FROM baseline_control bc
        JOIN control c ON c.id = bc.control_id
        WHERE bc.coverage_basis = 'assists'
        GROUP BY bc.baseline_version_id
    """))
    mapped = bind.execute(sa.text(
        "UPDATE baseline_control SET coverage_basis = 'customer_system' "
        "WHERE coverage_basis = 'assists'"
    )).rowcount
    print(f"0081: {mapped} baseline_control row(s) mapped from assists to customer_system")
    op.drop_constraint(_CK, "baseline_control", type_="check")
    op.create_check_constraint(
        _CK, "baseline_control", "coverage_basis IN ('customer_system', 'platform_only')"
    )


def downgrade() -> None:
    # The value is allowed again; which rows held it is in audit_log, and
    # they are not moved back, because nothing distinguished them.
    op.drop_constraint(_CK, "baseline_control", type_="check")
    op.create_check_constraint(
        _CK,
        "baseline_control",
        "coverage_basis IN ('customer_system', 'platform_only', 'assists')",
    )
