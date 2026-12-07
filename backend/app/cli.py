"""WinGRC command line.

Lets you run the full pilot loop without a browser:

    wingrc seed --org "GSM Metals" workbook.xlsx     # import (with reconcile)
    wingrc scope --org "GSM Metals" --type device     # inspect source of truth
    wingrc render --org "GSM Metals" 3.1.1c-authorized-devices out.xlsx
"""

from __future__ import annotations

from pathlib import Path

import typer
from sqlalchemy import text

from . import repo
from .catalog import ALL_VIEWS, VIEWS_BY_ID
from .db import SessionLocal
from .domain import ChangeType, EntityType
from .importers.workbook import parse_workbook, resolve_canonical_device_attributes
from .models import Organization
from .reconcile import reconcile
from .render import render_view
from .seeds.baselines import seed_baselines
from .seeds.catalog import seed_catalog

app = typer.Typer(help="WinGRC — open CMMC scope and documentation tooling.")

# reset-dev's production guard (see _reset_dev_guard_error below) allowlists
# exactly this codebase's established two-value WINGRC_ENVIRONMENT
# convention (config.py's Settings.environment default, .env.example,
# auth.py's cookie-Secure check) -- "development" or "production", nothing
# else. No "dev"/"test"/"local"/"staging" has ever been used anywhere in
# this repo, so the allowlist doesn't invent one either.
_RESET_DEV_ALLOWED_ENVIRONMENTS = frozenset({"development"})


def _reset_dev_guard_error(raw_env: str | None) -> str | None:
    """Return an actionable refusal message if `raw_env` -- the raw
    WINGRC_ENVIRONMENT value read straight from the environment, or None if
    the variable is unset -- doesn't clear reset-dev's safety allowlist.
    Returns None if it's safe to proceed.

    Fails CLOSED: unset, "production", and any unrecognized or misspelled
    value all refuse -- only an exact (case/whitespace-insensitive) match
    against _RESET_DEV_ALLOWED_ENVIRONMENTS proceeds. This deliberately
    reads raw os.environ rather than config.get_settings().environment:
    Settings.environment defaults to "development" whenever the variable
    is entirely unset, which would silently treat "nobody configured this
    on a fresh production deploy" -- the most likely real-world way to hit
    this -- as if it were a real dev box.
    """
    normalized = (raw_env or "").strip().lower()
    if normalized in _RESET_DEV_ALLOWED_ENVIRONMENTS:
        return None
    shown = repr(raw_env) if raw_env is not None else "unset"
    allowed = sorted(_RESET_DEV_ALLOWED_ENVIRONMENTS)
    return (
        f"Refusing to run: WINGRC_ENVIRONMENT is {shown}, but reset-dev "
        f"only runs when it's set to one of {allowed!r}. reset-dev "
        "irreversibly deletes assessment data and audit history -- an "
        "unset or unrecognized environment must refuse, not proceed. Set "
        "WINGRC_ENVIRONMENT=development for a normal dev/test setup."
    )


_OWNER_OVERRIDE = (
    'Run it as the owner: WINGRC_DATABASE_URL="$WINGRC_MIGRATION_DATABASE_URL" wingrc ...'
    " (docs/deployment.md, \"The CLI runs as the app role\")."
)


def _refuse_hidden_rows(e: Exception) -> None:
    typer.echo(f"Refusing to run: {e}. {_OWNER_OVERRIDE}", err=True)
    raise typer.Exit(code=1) from e


@app.command()
def seed(
    workbook: Path = typer.Argument(..., help="Authorized-Entities .xlsx to import"),
    org: str = typer.Option(..., help="Organization (tenant) name"),
    apply: bool = typer.Option(
        False, help="Apply the reconcile result (default: dry-run only)"
    ),
) -> None:
    """Import a workbook, show the reconcile diff, and optionally apply it."""
    incoming = parse_workbook(workbook)
    session = SessionLocal()
    try:
        org_row = repo.get_or_create_org(session, org)
        attr_warnings = resolve_canonical_device_attributes(session, org_row.id, incoming)
        current = repo.list_entities(session, org_row.id)
        result = reconcile(current, incoming)
        typer.echo(f"Reconcile summary: {result.summary()}")
        for c in result.of(ChangeType.NEW, ChangeType.CHANGED, ChangeType.MISSING):
            typer.echo(f"  [{c.change_type.value:<8}] {c.entity_type.value}: {c.natural_key}")
        for msgs in attr_warnings.values():
            for msg in msgs:
                typer.echo(f"  [warning ] {msg}")
        if apply:
            for c in result.of(ChangeType.NEW, ChangeType.CHANGED):
                repo.upsert(session, org_row.id, c.incoming)
            session.commit()
            typer.echo("Applied. Scope graph is now the source of truth.")
        else:
            typer.echo("Dry-run only. Re-run with --apply to write.")
    finally:
        session.close()


@app.command()
def scope(
    org: str = typer.Option(..., help="Organization (tenant) name"),
    type: str = typer.Option(None, "--type", help="Filter by entity type"),
) -> None:
    """Print the current scope graph (the live source of truth)."""
    session = SessionLocal()
    try:
        org_row = repo.get_or_create_org(session, org)
        et = EntityType(type) if type else None
        for e in repo.list_entities(session, org_row.id, et):
            cat = e.scope_category.value if e.scope_category else "-"
            typer.echo(f"{e.entity_type.value:<18} {cat:<12} {e.natural_key}")
    finally:
        session.close()


@app.command()
def render(
    view_id: str = typer.Argument(..., help="View id, e.g. 3.1.1c-authorized-devices"),
    out: Path = typer.Argument(..., help="Output .xlsx path"),
    org: str = typer.Option(..., help="Organization (tenant) name"),
) -> None:
    """Generate an assessor-ready list from the scope graph."""
    view = VIEWS_BY_ID.get(view_id)
    if view is None:
        ids = ", ".join(v.id for v in ALL_VIEWS)
        raise typer.BadParameter(f"Unknown view. Available: {ids}")
    session = SessionLocal()
    try:
        org_row = repo.get_or_create_org(session, org)
        entities = repo.list_entities(session, org_row.id, view.entity_type)
        path = render_view(view, entities, out)
        typer.echo(f"Wrote {path}")
    finally:
        session.close()


@app.command(name="seed-catalog")
def seed_catalog_cmd(
    db_url: str = typer.Option(None, "--db-url", help="Override DATABASE_URL"),
) -> None:
    """Load the CMMC L2 control catalog into the database (idempotent)."""
    import os

    if db_url:
        os.environ["DATABASE_URL"] = db_url

    from .db import SessionLocal as _SL  # re-import to pick up env override

    session = _SL()
    try:
        result = seed_catalog(session)
        session.commit()
        typer.echo(
            f"Catalog seeded: framework {result['framework_id']}, "
            f"{result['controls']} controls, {result['objectives']} objectives "
            f"({result['official_guidance']} with official guidance, "
            f"{result['practitioner_notes']} with practitioner notes)."
        )
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@app.command(name="backfill-missing-control-states")
def backfill_missing_control_states_cmd(
    reason: str = typer.Option(
        ...,
        help="Why this backfill is running -- recorded verbatim in every "
        "audit_log entry this writes, so the score change is explainable.",
    ),
    apply: bool = typer.Option(
        False, help="Apply the backfill (default: dry-run only, no writes committed)"
    ),
    db_url: str = typer.Option(None, "--db-url", help="Override DATABASE_URL"),
) -> None:
    """For every assessment, add a control_state row (not_met/customer_owns)
    for any framework objective missing one, and recompute SPRS. Run after
    seed-catalog adds a new objective to an already-seeded catalog -- e.g.
    the 2026-09 4-objective gap fix (see docs/roadmap.md). Defaults to
    dry-run; pass --apply to commit. Always review the dry-run report
    before applying -- scores can move, downward, for assessments that
    previously looked more complete than they were.
    """
    import os

    if db_url:
        os.environ["DATABASE_URL"] = db_url

    from .db import SessionLocal as _SL  # re-import to pick up env override
    from .engine import TenantRowsHidden, backfill_missing_control_states

    session = _SL()
    try:
        try:
            results = backfill_missing_control_states(session, reason=reason, dry_run=not apply)
        except TenantRowsHidden as e:
            _refuse_hidden_rows(e)
        if not results:
            typer.echo(
                "No assessments need backfilling -- every objective already "
                "has a control_state row."
            )
            return
        for r in results:
            delta = r["sprs_after"] - r["sprs_before"]
            typer.echo(
                f"{r['org_name']} / {r['assessment_name']} ({r['assessment_id']}): "
                f"+{r['objectives_added']} objective(s) {r['added_objective_keys']} -- "
                f"SPRS {r['sprs_before']} -> {r['sprs_after']} ({delta:+d})"
            )
        if apply:
            tail = " Applied."
        else:
            tail = " DRY RUN -- nothing written. Re-run with --apply to commit."
        typer.echo(f"\n{len(results)} assessment(s) affected.{tail}")
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@app.command(name="sprs-rescore")
def sprs_rescore_cmd(
    reason: str = typer.Option(
        ..., help="Why the scores are being recomputed -- recorded verbatim in "
        "every audit row this writes."
    ),
    apply: bool = typer.Option(False, help="Write the new scores (default: dry-run only)"),
) -> None:
    """Recompute every assessment's stored SPRS score after a scoring-rule
    change, and print each one: before, after, and the practices that
    stopped deducting. Writes only where a score moves, with an audit row
    each. A row marked UNEXPLAINED moved by more than its not-applicable
    practices account for: a finding, not a rounding difference
    (engine.rescore_assessments; docs/roadmap.md, "N/A objectives stop
    deducting")."""
    from .engine import TenantRowsHidden, rescore_assessments

    session = SessionLocal()
    try:
        try:
            results = rescore_assessments(session, reason=reason, dry_run=not apply)
        except TenantRowsHidden as e:
            _refuse_hidden_rows(e)
        moved = [r for r in results if r["sprs_after"] != r["sprs_before"]]
        for r in results:
            delta = (
                f"{r['sprs_after'] - r['sprs_before']:+d}"
                if r["sprs_before"] is not None else "n/a"
            )
            typer.echo(
                f"{r['org_name']} / {r['assessment_name']} ({r['assessment_id']}): "
                f"SPRS {r['sprs_before']} -> {r['sprs_after']} ({delta}); "
                f"stopped deducting: {', '.join(r['stopped_deducting']) or 'none'}"
                f"{'' if r['explained'] else ' -- UNEXPLAINED'}"
            )
        unexplained = sum(1 for r in results if not r["explained"])
        tail = " Applied." if apply else " DRY RUN -- nothing written. Re-run with --apply."
        typer.echo(
            f"\n{len(results)} assessment(s), {len(moved)} moved, {unexplained} unexplained.{tail}"
        )
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


_TEST_ORGS = "SELECT id FROM organization WHERE name != 'Acme MSP'"


def _add_where(sql: str, extra: str) -> str:
    """Append an additional WHERE condition to a DELETE/UPDATE statement
    that may or may not already have one. `extra` is a bare boolean
    expression (e.g. "org_id IN (...)"), not a full clause."""
    if not extra:
        return sql
    return f"{sql} AND {extra}" if " WHERE " in sql else f"{sql} WHERE {extra}"


def _org_scope(orgs_only: bool, column: str = "org_id") -> str:
    """Boolean expression restricting a directly org_id-owning row to test
    orgs, or "" (no restriction — every org) when orgs_only is False.
    Passed to _add_where. `column` lets a table whose org_id column is
    reached via a join (rather than being its own column) substitute the
    joined expression, e.g. "control_state_id IN (SELECT id FROM
    control_state WHERE org_id IN (...))"."""
    if not orgs_only:
        return ""
    if column == "org_id":
        return f"org_id IN ({_TEST_ORGS})"
    return f"{column} IN (SELECT id FROM control_state WHERE org_id IN ({_TEST_ORGS}))"


def _as_count_sql(sql: str) -> str:
    """Turn one _reset_dev_plan() DELETE/UPDATE statement into the
    equivalent SELECT COUNT(*) over the same rows it would affect — string
    surgery over the same SQL, not an independently maintained list, so a
    preview count can never drift from what _reset_dev() actually deletes.
    Every current plan entry is a plain `DELETE FROM <table> [WHERE ...]`
    or `UPDATE <table> SET ... [WHERE ...]` — no joins, no RETURNING — so
    splitting on the first " WHERE "/" SET " is unambiguous even though
    some WHERE clauses embed their own nested subquery WHEREs (the first
    occurrence in the string is always the outer one, since it's written
    first)."""
    if sql.startswith("DELETE FROM "):
        rest = sql[len("DELETE FROM ") :]
        table, _, where = rest.partition(" WHERE ")
        return f"SELECT COUNT(*) FROM {table.strip()}" + (f" WHERE {where}" if where else "")
    if sql.startswith("UPDATE "):
        rest = sql[len("UPDATE ") :]
        table = rest.split(" SET ", 1)[0].strip()
        _, _, where = rest.partition(" WHERE ")
        return f"SELECT COUNT(*) FROM {table}" + (f" WHERE {where}" if where else "")
    raise ValueError(f"Don't know how to count for: {sql!r}")


def _reset_dev_plan(orgs_only: bool = False) -> list[tuple[str, str, str]]:
    """The single source of truth for what reset-dev does: a list of
    (label, kind, sql) tuples in FK-safe order, where kind is "DELETE" or
    "UPDATE". Both _reset_dev() (executes them) and _preview_counts()
    (counts what they would affect, via _as_count_sql) build from this one
    plan, so the numbers a user confirms against are mechanically
    guaranteed to match what actually runs — not a hand-maintained
    parallel description that can go stale (see this command's own
    misleading-confirmation incident).

    Keeps: framework key='nist-800-171-r2' and org name='Acme MSP'.
    Tiers 0-3 (the assessment-layer tables) are unconditional by default —
    Acme MSP's assessment data is wiped alongside every test org's, which
    is exactly the behavior that surprised the person running this. Pass
    orgs_only=True to scope Tiers 0-3 to test orgs only instead (see
    --orgs-only on the reset-dev command), leaving every org's assessment
    layer — including the kept org's — untouched. Tiers 4-5 (test
    framework/product/baseline catalog rows) and Tier 6 (test org
    identity: contact/scope_entity/organization/audit_log) are unaffected
    by orgs_only — they were already scoped to "not Acme MSP" (Tier 6) or
    org-independent (Tiers 4-5) before this option existed.
    """
    scope_org = _org_scope(orgs_only)  # system_description has org_id directly
    scope_cs = _org_scope(orgs_only, "control_state_id")  # via control_state join
    plan: list[tuple[str, str, str]] = []

    # ------------------------------------------------------------------ #
    # Tier 0 — clear FK pointers that would block Tier 3's evidence wipe. #
    # system_description's pinned diagram slots (migration 0029) point at #
    # evidence.id with no ON DELETE action, and system_description itself #
    # is never deleted here (it only cascades away when its owning org is #
    # deleted — which never happens for Acme MSP, and Tier 3 wipes        #
    # `evidence` for every affected org). Null the pointers first so the  #
    # evidence delete below doesn't hit a foreign-key violation.          #
    # ------------------------------------------------------------------ #
    plan.append((
        "system_description (diagram slots cleared)", "UPDATE",
        _add_where(
            "UPDATE system_description SET network_diagram_evidence_id = NULL, "
            "data_flow_diagram_evidence_id = NULL "
            "WHERE network_diagram_evidence_id IS NOT NULL "
            "OR data_flow_diagram_evidence_id IS NOT NULL",
            scope_org,
        ),
    ))

    # ------------------------------------------------------------------ #
    # Tier 1 — junction/leaf tables: no other table FKs point at them     #
    # ------------------------------------------------------------------ #
    plan.append(("raci_assignment", "DELETE",
        _add_where("DELETE FROM raci_assignment", scope_cs)))
    plan.append(("evidence_state_link", "DELETE",
        _add_where("DELETE FROM evidence_state_link", scope_cs)))
    # References evidence_task.id AND control_state.id, neither ON DELETE
    # CASCADE — must go before both (Tier 2's evidence_task, Tier 3's
    # control_state) or their deletes below raise a foreign-key violation.
    plan.append(("evidence_task_state_link", "DELETE",
        _add_where("DELETE FROM evidence_task_state_link", scope_cs)))

    # ------------------------------------------------------------------ #
    # Tier 2 — tables that reference control_state                        #
    # ------------------------------------------------------------------ #
    plan.append(("control_state_history", "DELETE",
        _add_where("DELETE FROM control_state_history", scope_cs)))
    plan.append(("evidence_task", "DELETE",
        _add_where("DELETE FROM evidence_task", scope_org)))
    # poa_m_item.finding_id -> finding.id has no ON DELETE action, so
    # poa_m_item must be deleted before finding, not after (the reverse of
    # the order these two used to run in — deleting finding first raised a
    # foreign-key violation the moment a poa_m_item referenced it).
    plan.append(("poa_m_item", "DELETE",
        _add_where("DELETE FROM poa_m_item", scope_org)))
    plan.append(("finding", "DELETE",
        _add_where("DELETE FROM finding", scope_org)))
    plan.append(("implementation_statement", "DELETE",
        _add_where("DELETE FROM implementation_statement", scope_org)))
    plan.append(("sprs_snapshot", "DELETE",
        _add_where("DELETE FROM sprs_snapshot", scope_org)))

    # ------------------------------------------------------------------ #
    # Tier 3 — core assessment tables                                     #
    # ------------------------------------------------------------------ #
    plan.append(("control_state", "DELETE",
        _add_where("DELETE FROM control_state", scope_org)))
    plan.append(("assessment", "DELETE",
        _add_where("DELETE FROM assessment", scope_org)))
    plan.append(("org_product", "DELETE",
        _add_where("DELETE FROM org_product", scope_org)))
    plan.append(("evidence", "DELETE",
        _add_where("DELETE FROM evidence", scope_org)))

    # ------------------------------------------------------------------ #
    # Tier 4 — FK safety: remove baseline rows and test products before   #
    # deleting test framework catalog rows in Tier 5. Org-independent —   #
    # unaffected by orgs_only. "Test products" = any product whose        #
    # framework_id points at a non-production framework (created by       #
    # integration tests).                                                 #
    # ------------------------------------------------------------------ #
    _KEEP_FW = "SELECT id FROM framework WHERE key = 'nist-800-171-r2'"
    _TEST_FW = "SELECT id FROM framework WHERE key != 'nist-800-171-r2'"
    _TEST_CTRL = f"SELECT id FROM control WHERE framework_id NOT IN ({_KEEP_FW})"
    _TEST_PRODS = f"SELECT id FROM product WHERE framework_id IN ({_TEST_FW})"

    plan.append(("baseline_evidence_spec (test)", "DELETE",
        f"DELETE FROM baseline_evidence_spec WHERE baseline_control_id IN ("
        f"  SELECT id FROM baseline_control"
        f"  WHERE control_id IN ({_TEST_CTRL}) OR product_id IN ({_TEST_PRODS})"
        f")"))
    plan.append(("baseline_control (test)", "DELETE",
        f"DELETE FROM baseline_control"
        f" WHERE control_id IN ({_TEST_CTRL}) OR product_id IN ({_TEST_PRODS})"))
    # Products that reference test frameworks must go before the framework rows.
    plan.append(("product (test fw)", "DELETE",
        f"DELETE FROM product WHERE framework_id IN ({_TEST_FW})"))

    # ------------------------------------------------------------------ #
    # Tier 5 — test framework catalog rows. Org-independent.               #
    # ------------------------------------------------------------------ #
    plan.append(("assessment_objective (test fw)", "DELETE",
        f"DELETE FROM assessment_objective WHERE control_id IN ("
        f"  SELECT id FROM control WHERE framework_id IN ({_TEST_FW})"
        f")"))
    plan.append(("control (test fw)", "DELETE",
        f"DELETE FROM control WHERE framework_id IN ({_TEST_FW})"))
    plan.append(("framework (test)", "DELETE",
        "DELETE FROM framework WHERE key != 'nist-800-171-r2'"))

    # ------------------------------------------------------------------ #
    # Tier 6 — test org data, scoped to non-Acme-MSP orgs only regardless #
    # of orgs_only (that's already exactly what orgs_only asks for: test  #
    # orgs go away entirely; the kept org's identity never has).          #
    #                                                                      #
    # contact: has ON DELETE CASCADE on org_id, so this delete is          #
    #   belt-and-suspenders for clarity, not load-bearing.                 #
    # scope_entity: org_id is a plain column, not a foreign key at all —   #
    #   must be done manually or it would silently survive with a          #
    #   dangling org_id once the organization row is gone.                 #
    # audit_log: org_id has NO ON DELETE action (no CASCADE, no SET        #
    #   NULL) — deliberately: an append-only audit log must never let a    #
    #   row disappear as a side effect of deleting the org it references   #
    #   in production. That's exactly why this dev-only wipe utility is    #
    #   the right place to delete audit rows explicitly rather than        #
    #   adding a schema-level cascade — see the reset-dev command's        #
    #   docstring. Scoped to test orgs only: Acme MSP's own audit_log      #
    #   rows (org_id NOT IN this set) are never touched, and rows with     #
    #   org_id IS NULL (system-level events with no org) are untouched     #
    #   too, since NULL never matches an IN() list.                        #
    #                                                                      #
    # user / user_session / api_token / org_membership / system_description #
    #   all carry ON DELETE CASCADE on their org_id (or, for               #
    #   org_membership/api_token/user_session, transitively via user_id -> #
    #   user.id which itself cascades from organization) — verified        #
    #   2026-09-09 against the current schema. No explicit delete needed;  #
    #   they disappear for free the moment the organization row below is   #
    #   deleted. (system_description's own org_id cascades fine — its      #
    #   *diagram* FKs to evidence.id are the part that doesn't, handled    #
    #   in Tier 0 above.)                                                  #
    #                                                                      #
    # deployment_settings.msp_org_id has no ON DELETE action either, but   #
    #   is deliberately NOT handled here: it's a singleton naming which    #
    #   org IS this deployment's own MSP (set once at bootstrap), and on   #
    #   a correctly-bootstrapped dev box that's always 'Acme MSP' — never  #
    #   one of the test orgs this tier deletes. If that invariant is ever  #
    #   violated, the DELETE FROM organization below should fail loudly    #
    #   rather than this function silently reassigning deployment          #
    #   identity to paper over it.                                         #
    # ------------------------------------------------------------------ #
    plan.append(("audit_log (test orgs)", "DELETE",
        f"DELETE FROM audit_log WHERE org_id IN ({_TEST_ORGS})"))
    plan.append(("contact (test orgs)", "DELETE",
        f"DELETE FROM contact WHERE org_id IN ({_TEST_ORGS})"))
    plan.append(("scope_entity (test orgs)", "DELETE",
        f"DELETE FROM scope_entity WHERE org_id IN ({_TEST_ORGS})"))
    plan.append(("organization (test)", "DELETE",
        "DELETE FROM organization WHERE name != 'Acme MSP'"))

    return plan


def _reset_dev(session, orgs_only: bool = False) -> dict[str, int]:
    """Execute _reset_dev_plan() in order, returning {label: rows_affected}."""
    deleted: dict[str, int] = {}
    for label, _kind, sql in _reset_dev_plan(orgs_only):
        r = session.execute(text(sql))
        session.flush()
        deleted[label] = r.rowcount
    return deleted


def _preview_counts(session, orgs_only: bool = False) -> dict[str, int]:
    """SELECT COUNT(*) for every _reset_dev_plan() entry, without executing
    it — what the operator sees before confirming. See _as_count_sql for
    why this can't drift from what _reset_dev() actually deletes."""
    return {
        label: session.execute(text(_as_count_sql(sql))).scalar()
        for label, _kind, sql in _reset_dev_plan(orgs_only)
    }


def _keep_summary(session) -> dict[str, int]:
    """Counts backing the 'Will KEEP' line — Acme MSP's own identity data,
    which no tier ever touches. Computed fresh each run, same reasoning as
    _preview_counts: a hand-written description of "what's safe" is
    exactly the kind of thing that goes stale (see this command's own
    misleading confirmation-wording incident)."""
    acme_id = session.execute(
        text("SELECT id FROM organization WHERE name = 'Acme MSP'")
    ).scalar()
    if acme_id is None:
        return {"contacts": 0, "scope_entities": 0}
    return {
        "contacts": session.execute(
            text("SELECT count(*) FROM contact WHERE org_id = :id"), {"id": acme_id}
        ).scalar(),
        "scope_entities": session.execute(
            text("SELECT count(*) FROM scope_entity WHERE org_id = :id"), {"id": acme_id}
        ).scalar(),
    }


def _format_preview(counts: dict[str, int], keep: dict[str, int], orgs_only: bool) -> str:
    """The dry-run-style preview shown before the confirm prompt (or, under
    --yes, this is skipped — but _format_result below still prints
    unconditionally). Real counts from the actual database, not a static
    description — see this command's own incident for why that matters:
    a static "keeping org X" line reads as "X is safe," which was false."""
    width = max((len(label) for label, _ in counts.items()), default=0)
    lines = ["Will DELETE:"]
    lines += [f"  {label:<{width}}  {n}" for label, n in counts.items()]
    lines.append("")
    if orgs_only:
        lines.append(
            "--orgs-only: this deletes test orgs entirely (identity + their own "
            "assessment layer) but does NOT touch any other org's assessments, "
            "control states, evidence, or findings — including the kept org's."
        )
    else:
        lines.append(
            "This deletes assessments, control states, evidence, findings, and "
            "RACI/diagram data for EVERY org, including 'Acme MSP' — not just "
            "test orgs. Acme MSP's identity is kept; its assessment-layer work "
            "is not. Use --orgs-only to keep every org's assessment layer and "
            "remove only test orgs."
        )
    lines.append("")
    lines.append("Will KEEP:")
    lines.append("  framework 'nist-800-171-r2' (CMMC L2 catalog, re-seeded after wipe)")
    lines.append(
        f"  org 'Acme MSP' (profile, {keep['contacts']} contacts, "
        f"{keep['scope_entities']} scope entities)"
    )
    return "\n".join(lines)


def _format_result(deleted: dict[str, int]) -> str:
    width = max((len(label) for label in deleted), default=0)
    lines = ["Rows affected:"]
    lines += [f"  {label:<{width}}  {n}" for label, n in deleted.items()]
    return "\n".join(lines)


def _backup_dir() -> Path:
    import os

    return Path(os.environ.get("WINGRC_RESET_DEV_BACKUP_DIR", "/backups"))


def _preflight_backup(db_url) -> Path:
    """pg_dump the target database to a timestamped file before
    _reset_dev() touches anything. Raises RuntimeError on any failure
    (including pg_dump not being on PATH) — the caller must treat that as
    fatal and skip the wipe entirely: no backup, no wipe.

    Custom format (pg_restore-loadable), not plain SQL: the documented
    recovery path for a bad reset-dev run is "load it into a scratch
    database, then selectively copy the kept org's rows across" — never a
    wholesale restore over the live dev DB, which would roll back
    unrelated work and clobber the append-only audit log — and
    pg_restore's -t/-n filtering makes that far more tractable than
    grepping a plain-text dump.
    """
    import subprocess
    from datetime import UTC, datetime

    backup_dir = _backup_dir()
    backup_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    dest = backup_dir / f"reset-dev-{timestamp}.dump"
    pg_url = db_url.set(drivername="postgresql").render_as_string(hide_password=False)

    try:
        result = subprocess.run(
            ["pg_dump", "--format=custom", "--file", str(dest), pg_url],
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as e:
        raise RuntimeError(f"pg_dump not found on PATH: {e}") from e

    if result.returncode != 0 or not dest.exists():
        raise RuntimeError(
            f"pg_dump failed (exit {result.returncode}): {result.stderr.strip()}"
        )
    return dest


@app.command(name="reset-dev")
def reset_dev(
    yes: bool = typer.Option(False, "--yes", help="Skip confirmation prompt"),
    orgs_only: bool = typer.Option(
        False,
        "--orgs-only",
        help=(
            "Delete test orgs (identity + their own assessment layer) only — "
            "every other org's assessments/control states/evidence/findings, "
            "including the kept org's, are left untouched. Use this for the "
            "common case (cleaning up a stray verification org) instead of "
            "the full reset."
        ),
    ),
) -> None:
    """Restore the dev DB to a clean state: CMMC L2 catalog + 'Acme MSP' org,
    with Acme MSP's own assessment layer wiped alongside every test org's
    unless --orgs-only is given.

    Deletes all test-framework rows and test-org rows that integration tests
    leave behind when they commit against the dev database.  Safe to run
    repeatedly; the catalog seed step is idempotent.

    A pre-flight `pg_dump` of the whole target database is taken before
    anything is deleted, every time, regardless of --yes or --orgs-only —
    see _preflight_backup. If the dump fails, this command aborts without
    deleting anything.

    NEVER run this against a production database. Enforced below, not just
    documented — `--yes` skips the confirmation prompt but never bypasses
    the environment allowlist check (fails closed: unset, "production", or
    any unrecognized value all refuse — see _reset_dev_guard_error).
    """
    import os

    from sqlalchemy import select

    guard_error = _reset_dev_guard_error(os.environ.get("WINGRC_ENVIRONMENT"))
    if guard_error is not None:
        typer.echo(guard_error)
        raise typer.Exit(code=1)

    session = SessionLocal()
    try:
        # .engine.url, not .url directly: get_bind() returns an Engine in
        # production (SessionLocal is Engine-bound), but a Connection when
        # a caller binds a Session directly to one (as the test suite's
        # db_session fixture does, for its per-test savepoint isolation) --
        # Connection has no .url of its own, only .engine.url. Both Engine
        # and Connection expose .engine (an Engine's .engine is itself), so
        # this one line handles both without caring which it got.
        db_url = session.get_bind().engine.url  # type: ignore[attr-defined]
        counts = _preview_counts(session, orgs_only)
        keep = _keep_summary(session)

        if not yes:
            typer.echo(f"Target database: {db_url}")
            typer.echo(_format_preview(counts, keep, orgs_only))
            typer.confirm("Proceed?", abort=True)

        try:
            backup_path = _preflight_backup(db_url)
        except RuntimeError as e:
            typer.echo(f"Pre-flight backup failed — aborting WITHOUT deleting anything: {e}")
            raise typer.Exit(code=1) from e
        # The password is echoed here (unlike the masked "Target database"
        # line above) because these commands are unusable without it and
        # reset-dev only ever runs in "development" -- the guard above
        # refuses everywhere else -- where this is docker-compose.yml's
        # fixed, already-in-source-control default credential, not a
        # per-user secret.
        typer.echo(
            f"Pre-flight backup written to {backup_path}\n"
            f"  To inspect or selectively recover from it, load it into a NEW,\n"
            f"  explicitly-named scratch database first -- never restore it over\n"
            f"  this live one (that would roll back everything committed since the\n"
            f"  dump and clobber the append-only audit log), and don't pass -C to\n"
            f"  pg_restore for this either: -C creates/targets the dump's own\n"
            f"  embedded database name, not whatever scratch name you ask for.\n"
            f"  From the host (this container has pg_restore but not psql):\n"
            f"    docker compose exec db psql -U {db_url.username} -d postgres"
            f" -c 'CREATE DATABASE wingrc_scratch'\n"
            f"  Then, from inside this container:\n"
            f"    PGPASSWORD={db_url.password} pg_restore -h {db_url.host}"
            f" -p {db_url.port} -U {db_url.username} -d wingrc_scratch {backup_path}"
        )

        deleted = _reset_dev(session, orgs_only)

        # Ensure the canonical org exists
        acme = session.scalars(
            select(Organization).where(Organization.name == "Acme MSP")
        ).first()
        if acme is None:
            session.add(Organization(name="Acme MSP"))
            session.flush()
            typer.echo("Created 'Acme MSP' org.")

        # Re-seed catalog (idempotent — updates discussion/official-guidance
        # text; never overwrites a reviewed practitioner note, see
        # seeds/catalog.py's _should_write_practitioner_notes)
        result = seed_catalog(session)
        session.commit()

        # Printed unconditionally — --yes skips the confirmation prompt,
        # not the record of what this run actually destroyed.
        typer.echo(
            f"\nDev DB reset complete.\n"
            f"  Catalog: {result['controls']} controls, {result['objectives']} objectives\n"
            + _format_result(deleted)
        )

        # Verification queries
        ctrl_count = session.execute(text("SELECT count(*) FROM control")).scalar()
        fw_count = session.execute(text("SELECT count(*) FROM framework")).scalar()
        org_count = session.execute(text("SELECT count(*) FROM organization")).scalar()
        typer.echo(
            f"\nVerification:\n"
            f"  frameworks : {fw_count}  (expected 1)\n"
            f"  controls   : {ctrl_count}  (expected 110)\n"
            f"  orgs       : {org_count}  (expected 1)"
        )
        if fw_count != 1 or ctrl_count != 110:
            typer.echo("WARNING: counts unexpected — check catalog YAML.")
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@app.command(name="lists-import")
def lists_import_cmd(
    library: Path = typer.Argument(
        ..., help="Template library root: holds 'New Lists', 'Changelog/Lists', 'Archive/Lists'"
    ),
    org_id: str = typer.Option(
        ..., help="Target org id. Required: there is deliberately no default."
    ),
    apply: bool = typer.Option(False, help="Write the import (default: dry-run only)"),
    overwrite_edit: list[str] = typer.Option(
        [],
        help="Replace this person's edit with the import: LIST_KEY@vN exactly as the dry run "
        "prints it under CONFLICTS. Repeat per edit; there is no 'all'.",
    ),
) -> None:
    """Import the list template library (roadmap L.1). Dry-run by default.

    A list a person edited since it was imported is a CONFLICT: the dry run
    lists it first, and --apply leaves it as it is unless that exact edit
    is named with --overwrite-edit.

    Reports every sheet -- importable, non-conforming, needs normalization,
    merged, superseded -- and what an apply would create. Re-running on the
    same folder proposes nothing. Runs as whatever WINGRC_DATABASE_URL names,
    scoped to the target org through row-level security: unlike seed/
    seed-catalog it writes one tenant's rows, so it needs no owner override.

    `--org-id` is required and nothing is inferred. This once defaulted to
    deployment_settings.msp_org_id, which on the live deployment named a
    leftover demo org (2026-10-10): a run without the flag would have put 45
    MSP templates into the wrong tenant. A command that writes this much
    names its target explicitly, and prints the org's name before acting.
    """
    import uuid as _uuid

    from .list_library import ImportRefused, apply_import, diff_import, record_import
    from .list_templates import plan_import
    from .models import Organization
    from .rls import set_current_org

    if overwrite_edit and not apply:
        typer.echo("--overwrite-edit only means something with --apply", err=True)
        raise typer.Exit(2)
    lists_root = library / "New Lists"
    if not lists_root.is_dir():
        typer.echo(f"No 'New Lists' folder under {library}", err=True)
        raise typer.Exit(2)
    changelog_root = library / "Changelog" / "Lists"
    plan = plan_import(lists_root, changelog_root, library / "Archive" / "Lists")

    session = SessionLocal()
    try:
        try:
            target = _uuid.UUID(org_id)
        except ValueError:
            typer.echo(f"--org-id {org_id!r} is not a UUID", err=True)
            raise typer.Exit(2) from None
        set_current_org(session, target)
        org = session.get(Organization, target)
        if org is None:
            typer.echo(f"No organization {target}", err=True)
            raise typer.Exit(2)
        typer.echo(f"Target org: {org.name} ({target}){' -- WRITING' if apply else ''}")

        by_status: dict[str, list] = {}
        for sh in plan.sheets:
            by_status.setdefault(sh.status, []).append(sh)
        files = {sh.file for sh in plan.sheets}
        typer.echo(f"Library: {len(files)} workbooks, {len(plan.sheets)} sheet results")
        for status in ("non_conforming", "superseded", "needs_normalization", "merged"):
            for sh in by_status.get(status, []):
                typer.echo(f"  [{status}] {sh.file}#{sh.sheet}: {sh.reason}")
        for path in plan.not_ingested:
            typer.echo(f"  [not ingested, by decision] {path}")
        defs = plan.definitions
        pending = by_status.get("needs_normalization", [])
        typer.echo(
            f"Distinct list definitions: {len(defs)} importable + {len(pending)} needing "
            f"normalization = {len(defs) + len(pending)} "
            f"(non-conforming files not counted: {len(by_status.get('non_conforming', []))})"
        )
        with_logs = [d for d in defs if d.changelogs]
        typer.echo(f"Changelog provenance attached to {len(with_logs)} list(s)")

        try:
            diff = (
                apply_import(session, target, plan, changelog_root, frozenset(overwrite_edit))
                if apply
                else diff_import(session, target, plan)
            )
        except ImportRefused as e:
            session.rollback()
            typer.echo(f"Refused: {e}", err=True)
            raise typer.Exit(2) from None
        conflicts = diff.of("conflict")
        if conflicts:
            typer.echo(
                f"CONFLICTS: {len(conflicts)} list(s) a person edited since import"
                f"{' -- left as they are' if apply else ''}:"
            )
            for a in conflicts:
                who = (a.edit.provenance or {}).get("saved_by") or "a person"
                typer.echo(
                    f"  {a.edit_ref}  saved by {who} {a.edit.created_at:%Y-%m-%d %H:%M} UTC; "
                    f"the import would change {', '.join(a.changed_fields)}"
                )
            typer.echo(
                "  To replace one, re-run with --apply --overwrite-edit <ref>, once per edit."
            )
        for action in ("create", "new_version", "unchanged", "conflict"):
            typer.echo(f"  {action}: {len(diff.of(action))}")
        for a in diff.of("new_version"):
            typer.echo(f"    {a.sheet.list_key}: {', '.join(a.changed_fields)}")
        if apply:
            record_import(session, target, plan, diff)
            session.commit()
            typer.echo("Applied.")
        else:
            typer.echo("Dry-run only. Re-run with --apply to write.")
    finally:
        session.close()


@app.command(name="lists-seed-odp")
def lists_seed_odp_cmd(
    org_id: str = typer.Option(
        ..., help="The MSP's org, where templates live. Required: there is no default."
    ),
    apply: bool = typer.Option(False, help="Write it (default: dry-run only)"),
    overwrite_edit: str | None = typer.Option(
        None, help="Replace a person's edit of the template: odp-dod-rev3@vN, as the dry run says."
    ),
) -> None:
    """Write the ODP list template (odp_template.py) into the MSP's org from
    the committed extraction of the DoD memo. Dry-run by default.

    Creates the template, writes a new version when the extraction or the
    glosses changed, and otherwise writes nothing. A version a person saved
    is a conflict: left alone unless that exact edit is named. `--org-id`
    is required for the reason `lists-import` gives: a command that writes
    templates names its target, and prints the org's name before acting.
    """
    import uuid as _uuid

    from . import odp_template
    from .models import Organization
    from .rls import set_current_org

    if overwrite_edit and not apply:
        typer.echo("--overwrite-edit only means something with --apply", err=True)
        raise typer.Exit(2)
    session = SessionLocal()
    try:
        try:
            target = _uuid.UUID(org_id)
        except ValueError:
            typer.echo(f"--org-id {org_id!r} is not a UUID", err=True)
            raise typer.Exit(2) from None
        set_current_org(session, target)
        org = session.get(Organization, target)
        if org is None:
            typer.echo(f"No organization {target}", err=True)
            raise typer.Exit(2)
        typer.echo(f"Target org: {org.name} ({target}){' -- WRITING' if apply else ''}")
        fixture = odp_template.load_fixture()
        guidance = odp_template.guidance_rows(fixture)
        typer.echo(
            f"Source: {fixture['source']['file']} (SHA-256 {fixture['source']['sha256'][:12]}...), "
            f"{len(fixture['rows'])} ODPs, {len(guidance)} given as guidance: {', '.join(guidance)}"
        )
        p = odp_template.plan(session, target)
        typer.echo(f"  {odp_template.LIST_KEY}: {p.action}"
                   + (f" ({', '.join(p.changed)})" if p.changed else ""))
        if p.action == "conflict":
            who = (p.current.provenance or {}).get("saved_by") or "a person"
            typer.echo(
                f"  CONFLICT: {p.edit_ref} was saved by {who}. "
                f"{'Left as it is.' if apply and not overwrite_edit else ''}"
                f" To replace it, re-run with --apply --overwrite-edit {p.edit_ref}."
            )
        if not apply:
            typer.echo("Dry-run only. Re-run with --apply to write.")
            return
        try:
            v = odp_template.apply(session, target, p, overwrite_edit)
        except odp_template.SeedRefused as e:
            session.rollback()
            typer.echo(f"Refused: {e}", err=True)
            raise typer.Exit(2) from None
        session.commit()
        typer.echo(f"Wrote version {v.version_number}." if v else "Nothing to write.")
    finally:
        session.close()


_ANONYMIZED_HOLDING = text(
    "SELECT id, memberships FROM auth.all_users_directory() "
    "WHERE deleted_at IS NOT NULL AND memberships <> '[]'::jsonb ORDER BY id"
)


@app.command(name="memberships-revoke-anonymized")
def memberships_revoke_anonymized_cmd(
    reason: str = typer.Option(
        ..., help="Why -- recorded verbatim in every audit row this writes."
    ),
    apply: bool = typer.Option(False, help="Revoke them (default: dry-run only)"),
) -> None:
    """Revoke the memberships anonymized accounts still hold. Dry-run by
    default.

    Anonymizing revokes an account's access since 2026-11-23
    (org_membership.revoke_every_membership). Rows from before then stay
    until this runs: on live, migration 0023's backfill gave three
    already-anonymized accounts Acme MSP memberships. Each is listed, then
    revoked with an `org_membership.revoke` row in its org's log. A
    deactivated account is never touched: Reactivate restores its rows.

    It runs as the app role. The accounts are read through
    auth.all_users_directory(), which no org filters, and each org's rows
    are written under that org; the run ends by reading the directory
    again and fails if any anonymized account still holds one.
    """
    from .org_membership import revoke_every_membership

    session = SessionLocal()
    try:
        holding = session.execute(_ANONYMIZED_HOLDING).all()
        if not holding:
            typer.echo("Nothing to do: no anonymized account holds a membership.")
            return
        for row in holding:
            for m in row.memberships:
                typer.echo(f"  anonymized {row.id}: {m['role']} on {m['org_name']} ({m['org_id']})")
        total = sum(len(r.memberships) for r in holding)
        if not apply:
            typer.echo(
                f"\n{total} membership(s) on {len(holding)} anonymized account(s). "
                "DRY RUN -- nothing written. Re-run with --apply."
            )
            return
        context = {"via": "cli:memberships-revoke-anonymized", "reason": reason}
        revoked = sum(
            len(revoke_every_membership(
                session, user_id=row.id, actor="cli:memberships-revoke-anonymized",
                actor_type="system", context=context,
            ))
            for row in holding
        )
        session.commit()
        left = session.execute(_ANONYMIZED_HOLDING).all()
        if left:
            typer.echo(f"Revoked {revoked}, but {len(left)} account(s) still hold one.", err=True)
            raise typer.Exit(1)
        typer.echo(f"\nRevoked {revoked} membership(s) on {len(holding)} anonymized account(s).")
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@app.command(name="review-cycles-detach-unattested")
def review_cycles_detach_unattested_cmd(
    org_id: str = typer.Option(
        ..., help="Target org id. Required: there is deliberately no default."
    ),
    apply: bool = typer.Option(False, help="Archive the links (default: dry-run only)"),
) -> None:
    """Detach the record of a review cycle that closed without attestation
    from the objectives it was attached to. Dry-run by default.

    Until 2026-10-19 a deadline close attached its record, which says
    nobody reviewed, to AC.L2-3.1.1[a]/[c] (docs/roadmap.md, "Review
    cycles attach only what attests"). Each link found is listed, then
    archived with an audit row giving the reason; the link row stays. A
    link a product's deactivation archived is included, so that
    product's reactivation cannot restore it. The record -- the Evidence
    row, its stored file, the cycle -- stays. It finds whatever is there
    when it runs, and a second run has nothing to do.
    """
    import uuid as _uuid

    from .review_cycles import detach_unattested, unattested_links
    from .rls import set_current_org

    session = SessionLocal()
    try:
        try:
            target = _uuid.UUID(org_id)
        except ValueError:
            typer.echo(f"--org-id {org_id!r} is not a UUID", err=True)
            raise typer.Exit(2) from None
        set_current_org(session, target)
        org = session.get(Organization, target)
        if org is None:
            typer.echo(f"No organization {target}", err=True)
            raise typer.Exit(2)
        typer.echo(f"Target org: {org.name} ({target}){' -- WRITING' if apply else ''}")
        found = (
            detach_unattested(session, org_id=target, actor="cli:review-cycles-detach-unattested")
            if apply
            else unattested_links(session, org_id=target)
        )
        if not found:
            typer.echo("Nothing to do: no record of an unattested close is attached.")
            return
        for f in found:
            typer.echo(
                f"  {f['evidence'].title} ({f['cycle'].status}, evidence {f['evidence'].id}) "
                f"-> {f['objective_key']} in {f['assessment_name']!r}"
                f"{' [archived by a deactivation]' if f['was_archived_by_product'] else ''}"
            )
        if apply:
            session.commit()
            typer.echo(
                f"Archived {len(found)} link(s), one audit row each. Link rows and records kept."
            )
        else:
            typer.echo(f"{len(found)} link(s). Dry-run only. Re-run with --apply to archive.")
    finally:
        session.close()


@app.command(name="ssp-import-preview")
def ssp_import_preview_cmd(
    ssp: Path = typer.Argument(..., help="The customer's existing SSP (.docx)"),
    org_id: str = typer.Option(..., help="Target org id. Required: there is no default."),
    assessment_id: str = typer.Option(..., help="Target assessment id, in that org."),
) -> None:
    """Read implementation statements from a customer's SSP, match each row to
    an 800-171A objective, and report what an import would write. Writes
    nothing: there is no --apply yet, by design (docs/roadmap.md,
    "Importing implementation statements from a customer's SSP").

    Reports every row: exact matches, and every row NOT accepted (no match,
    a match outside its family heading, an ambiguous match) in full. The
    source's Status column is tallied and never imported; Notes and RACI
    are not imported. Refuses a file it does not recognise, naming it, and
    a target it cannot see. The same file gives the same report.
    """
    import uuid as _uuid

    from .importers.ssp_docx import SspNotRecognised
    from .ssp_import import TargetNotVisible, preview_import, render

    try:
        org, assessment = _uuid.UUID(org_id), _uuid.UUID(assessment_id)
    except ValueError:
        typer.echo("--org-id and --assessment-id must be UUIDs", err=True)
        raise typer.Exit(2) from None
    session = SessionLocal()
    try:
        try:
            result = preview_import(session, ssp, org_id=org, assessment_id=assessment)
        except (SspNotRecognised, TargetNotVisible) as e:
            typer.echo(f"Refusing: {e}", err=True)
            raise typer.Exit(1) from e
        for line in render(result):
            typer.echo(line)
    finally:
        session.rollback()
        session.close()


@app.command(name="seed-baselines")
def seed_baselines_cmd(
    db_url: str = typer.Option(None, "--db-url", help="Override DATABASE_URL"),
) -> None:
    """Load product baselines from baselines/*.yaml into the database (idempotent)."""
    import os

    if db_url:
        os.environ["DATABASE_URL"] = db_url

    from .db import SessionLocal as _SL

    session = _SL()
    try:
        result = seed_baselines(session)
        session.commit()
        typer.echo(
            f"Baselines seeded: {result['products']} products, "
            f"{result['baseline_controls']} baseline controls, "
            f"{result['evidence_specs']} evidence specs, "
            f"{result['versions_created']} new baseline version(s) created."
        )
        if result["missing_controls"]:
            typer.echo(f"  Missing controls (not in catalog): {result['missing_controls']}")
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@app.command(name="rotate-credential-keys")
def rotate_credential_keys_cmd(
    apply: bool = typer.Option(
        False, help="Apply the rotation (default: dry-run only, no writes committed)"
    ),
    db_url: str = typer.Option(None, "--db-url", help="Override DATABASE_URL"),
) -> None:
    """Re-encrypt every stored IntegrationConnection credential onto the
    current primary key (crypto.py's WINGRC_CREDENTIAL_ENCRYPTION_KEYS,
    first-listed entry), updating credential_key_version to match.

    Defaults to dry-run; pass --apply to commit. Idempotent -- a row
    already labeled with the current primary is left untouched, so
    re-running after a successful rotation reports nothing to do.

    Fail-closed: every credential needing rotation is decrypt-checked
    before anything is written. If even one can't be decrypted with any
    configured key, --apply changes NOTHING and reports exactly which
    connector failed -- never a partial rotation, never a silent skip.

    A pre-flight `pg_dump` of the whole target database is taken before
    the write, every time --apply actually has something to do (skipped
    when there's nothing to rotate, since no write follows either) -- see
    _preflight_backup, the same helper reset-dev uses. If the dump fails,
    this command aborts without rotating anything.

    This changes WHICH KEY existing ciphertext is under; it does not
    change WINGRC_CREDENTIAL_ENCRYPTION_KEYS itself. The safe rotation
    sequence is: (1) add the new key to the env var ahead of the old one
    (new key becomes primary; both present) and restart the backend,
    (2) confirm the existing credential still decrypts (e.g. Test
    Connection on the Liongard card), (3) run this command --apply,
    (4) confirm every row now carries the new label and still decrypts,
    (5) only then remove the old key from the env var and restart,
    (6) confirm decryption still works with only the new key present.
    Removing the old key before step 4 is verified defeats the entire
    safety property this ordering exists for.
    """
    import os

    if db_url:
        os.environ["DATABASE_URL"] = db_url

    from .credential_rotation import rotate_credential_keys
    from .crypto import CredentialCipherError
    from .db import SessionLocal as _SL  # re-import to pick up env override

    session = _SL()
    try:
        try:
            preview = rotate_credential_keys(session, dry_run=True)
        except CredentialCipherError as e:
            typer.echo(f"Refusing to run: {e}")
            raise typer.Exit(code=1) from e

        typer.echo(f"Primary key label: {preview['primary_label']}")
        if preview["already_current"]:
            typer.echo(
                f"Already on primary ({len(preview['already_current'])}): "
                f"{preview['already_current']}"
            )
        if preview["failed"]:
            typer.echo(f"FAILED to decrypt ({len(preview['failed'])}) -- fix before retrying:")
            for f in preview["failed"]:
                typer.echo(f"  {f['connector_key']} (labeled {f['old_label']!r}): {f['error']}")
            typer.echo(
                "\nNothing written. Every configured key that could have "
                "decrypted these rows must be present in "
                "WINGRC_CREDENTIAL_ENCRYPTION_KEYS before rotating."
            )
            raise typer.Exit(code=1)

        if not preview["rotated"]:
            typer.echo("Nothing to rotate -- every credential is already on the primary key.")
            return

        for r in preview["rotated"]:
            typer.echo(
                f"  {r['connector_key']}: {r['old_label']!r} -> {r['new_label']!r}"
                f"{' (would rotate)' if not apply else ''}"
            )

        if not apply:
            typer.echo(
                f"\n{len(preview['rotated'])} credential(s) would be rotated. "
                "DRY RUN -- nothing written. Re-run with --apply to commit."
            )
            return

        db_url_obj = session.get_bind().engine.url  # type: ignore[attr-defined]
        try:
            backup_path = _preflight_backup(db_url_obj)
        except RuntimeError as e:
            typer.echo(f"Pre-flight backup failed -- aborting WITHOUT rotating anything: {e}")
            raise typer.Exit(code=1) from e
        typer.echo(f"Pre-flight backup written to {backup_path}")

        result = rotate_credential_keys(session, dry_run=False)
        typer.echo(f"\n{len(result['rotated'])} credential(s) rotated. Applied.")
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@app.command(name="jobs-run-due")
def jobs_run_due_cmd() -> None:
    """Run whatever registered scheduled jobs (scheduler.py) are due right
    now, then exit. This is the host-cron fallback path: an operator who'd
    rather not run the dedicated `worker` service (docker-compose.yml) can
    point cron at this instead --

        */1 * * * * docker compose exec -T backend wingrc jobs-run-due

    -- every minute is a reasonable interval regardless of any individual
    job's own, since a job that isn't due yet is a no-op call. This calls
    the exact same scheduler.run_due_jobs() the `worker` command's loop
    calls; there is only ever one implementation of "what's due."
    """
    from . import generate_jobs
    from .scheduler import run_due_jobs

    for outcome in run_due_jobs():
        typer.echo(outcome)
    # Queued baseline generates too (generate_jobs.py), one after another.
    while (outcome := generate_jobs.run_next()) is not None:
        typer.echo(outcome)


@app.command()
def worker(
    poll_interval: int = typer.Option(
        60, help="Seconds between checks for due jobs"
    ),
    generate_poll: int = typer.Option(
        2, help="Seconds between checks for a queued baseline generate"
    ),
) -> None:
    """Long-running loop for the dedicated `worker` service
    (docker-compose.yml): check scheduler.py's job registry every
    poll_interval seconds and run whatever is due. This is the whole
    scheduler mechanism's other half of jobs-run-due -- see that
    command's docstring; both call the identical run_due_jobs().

    Handles SIGTERM/SIGINT by finishing the current poll_interval sleep
    (or an in-flight run_due_jobs() call, which is never interrupted
    mid-job) and then exiting cleanly, rather than leaving `docker compose
    down`/`stop` to wait out its full timeout and SIGKILL this process --
    a job itself is never interrupted by this signal handling; only the
    sleep between polls is cut short.
    """
    import os
    import time

    from .generate_jobs import StopOnSignal, WorkerStopping
    from .health import worker_application_name
    from .scheduler import run_due_jobs

    # libpq reads PGAPPNAME at connect time, so every connection this
    # process opens carries the worker's own commit, and /health reads it
    # from pg_stat_activity (health.py). Set before the first connection.
    os.environ["PGAPPNAME"] = worker_application_name(os.environ.get("WINGRC_BUILD_SHA", "unknown"))

    # A baseline generate (generate_jobs.py) is checked for every
    # generate_poll seconds and run to its end; scheduled jobs every
    # poll_interval. A signal during a generate raises WorkerStopping
    # inside it, so the job is recorded as stopped by a deploy.
    signals = StopOnSignal()
    signals.install()

    typer.echo(
        f"wingrc worker starting (poll_interval={poll_interval}s, generate_poll={generate_poll}s)"
    )
    next_due_check = 0.0
    while not signals.stopping:
        if time.monotonic() >= next_due_check:
            for outcome in run_due_jobs():
                if outcome["outcome"] != "not_due":
                    typer.echo(outcome)
            next_due_check = time.monotonic() + poll_interval
        try:
            outcome = signals.run_generate()
        except WorkerStopping:
            break
        if outcome is not None:
            typer.echo(outcome)
            continue
        for _ in range(generate_poll):
            if signals.stopping:
                break
            time.sleep(1)
    typer.echo("wingrc worker stopping")


@app.command(name="generate-jobs-open")
def generate_jobs_open_cmd() -> None:
    """Print the baseline generates queued or running, one line each, and
    nothing when there are none. deploy.sh prints them as a warning before
    it restarts the worker, which ends a running one (generate_jobs.py).
    Reads only."""
    from . import generate_jobs
    from .db import SessionLocal

    session = SessionLocal()
    try:
        for j in generate_jobs.open_jobs_summary(session):
            step = f", {j['step']}" if j["step"] else ""
            typer.echo(
                f"{j['product_key']}: {j['status']}{step} "
                f"({j['steps_done']} of {j['steps_total']} model calls done)"
            )
    finally:
        session.close()


@app.command(name="route-probe")
def route_probe_cmd(
    base: str = typer.Option(
        "https://nginx", help="nginx as the backend container reaches it"
    ),
) -> None:
    """Ask every GET route through nginx without a session; print a
    `WARNING: route:` line for each redirect, for a protected route that
    does not answer 401 or 403, and for any 5xx, then one summary line.
    deploy.sh runs it after the health gate. Writes nothing. What it does
    not cover is app/route_probe.py's docstring."""
    from . import route_probe
    from .main import app as web

    found = route_probe.probes(web)
    lines = route_probe.run(found, route_probe.https_fetch(base))
    for line in lines:
        typer.echo(line)
    typer.echo(
        f"route probe: {len(found)} GET routes asked through {base} without a "
        f"session, {len(lines)} wrong; not asked: {', '.join(route_probe.NOT_PROBED)}"
    )


@app.command()
def views() -> None:
    """List the available CMMC list views."""
    for v in ALL_VIEWS:
        typer.echo(f"{v.id:<28} {','.join(v.control_ids):<26} {v.title}")


@app.command(name="snapshot-create")
def snapshot_create_cmd(
    dir: Path = typer.Option(..., "--dir", help="Snapshot root, mounted read-write"),
) -> None:
    """Take a local snapshot: the database and the object store as one set
    (snapshots.py). Not a backup -- same host as the data. Reads only.

    Exit 1 on refusal or failure, leaving earlier snapshots untouched.
    Exit 3 when the snapshot completed but rows already named objects the
    store did not hold (`missing_at_snapshot` in its manifest).
    """
    from . import snapshots
    from .config import get_settings
    from .storage import get_storage_client

    s = get_settings()
    try:
        result = snapshots.create(
            dir,
            storage=get_storage_client(),
            keep=s.snapshot_keep,
            max_total_bytes=s.snapshot_max_total_bytes,
            min_free_fraction=s.snapshot_min_free_fraction,
            log=typer.echo,
        )
    except snapshots.SnapshotError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(code=1) from e
    typer.echo(
        f"snapshot {result['id']}: {result['tables']} tables, {result['rows']} rows, "
        f"{result['objects']} objects, {result['bytes']} bytes -> {result['path']}"
    )
    if result["labels_in_use_not_configured"]:
        typer.echo(
            "WARNING: credentials are stored under key label(s) "
            f"{result['labels_in_use_not_configured']} that this environment does not configure",
            err=True,
        )
    if result["missing_at_snapshot"]:
        typer.echo(
            f"rows name {len(result['missing_at_snapshot'])} object(s) the store did not hold "
            "when copied; listed in the manifest as missing_at_snapshot",
            err=True,
        )
        raise typer.Exit(code=3)


@app.command(name="snapshot-restore")
def snapshot_restore_cmd(
    path: Path = typer.Argument(..., help="One snapshot directory"),
    skip_objects: bool = typer.Option(
        False, "--skip-objects", help="Mutation check only: leave the bucket empty"
    ),
) -> None:
    """Restore a snapshot into an EMPTY database and bucket; refuses anything
    else, so it cannot overwrite data. Then run snapshot-verify."""
    from . import snapshots
    from .storage import get_storage_client

    try:
        snapshots.restore(
            path, storage=get_storage_client(), restore_objects=not skip_objects, log=typer.echo
        )
    except snapshots.SnapshotError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(code=1) from e


@app.command(name="snapshot-verify")
def snapshot_verify_cmd(
    path: Path = typer.Argument(..., help="The snapshot directory that was restored"),
) -> None:
    """Check a restored database and bucket against the snapshot's manifest:
    schema head, row counts, SPRS recomputed, every object a row names
    fetched and compared, and every stored credential decrypted (reported
    as success or failure only). Exit 1 if any check fails."""
    from . import snapshots
    from .storage import get_storage_client

    try:
        checks = snapshots.verify(path, storage=get_storage_client())
    except snapshots.SnapshotError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(code=1) from e
    for c in checks:
        word = {True: "PASS", False: "FAIL", None: "NOT RUN"}[c.ok]
        typer.echo(f"{word:<8} {c.name}: {c.detail}")
        for p in c.problems[:20]:
            typer.echo(f"           {p}")
        if len(c.problems) > 20:
            typer.echo(f"           ... and {len(c.problems) - 20} more")
    failed = [c.name for c in checks if c.ok is False]
    verdict = f"FAILED ({', '.join(failed)})" if failed else "restored set matches"
    typer.echo(f"verdict: {verdict}")
    if failed:
        raise typer.Exit(code=1)


if __name__ == "__main__":
    app()
