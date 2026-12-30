"""The recommendation record: what one generate recommended for each row
of a mapping, and what the code found when it checked (Tool Import T.2,
docs/PLAN-tool-import.md sections 5.3 to 5.6; migration 0082).

The model's part is fields on the document call (importers/document.py).
This module checks them and keeps the result:

1. `check` runs once, straight after the document call, while the
   documents' text is in hand: every citation is looked for in the source
   it names (`recommendation_check.verify_citations`). The text is not
   kept, only each document's hash and length.
2. `build_rows` runs when the generate's result is assembled, and adds the
   held-back reasons (`recommendation_check.held_back`), which need the
   finished preview: what the row would change, what research said, and
   the row's validation problems.
3. `record` writes one `baseline_recommendation` row, in the transaction
   that marks the generate succeeded.

**It records a recommendation and decides nothing.** No function here
writes a `baseline_control`, a control state, a responsibility or a score,
and the held-back reasons hold nothing back yet: accepting from a
recommendation is T.3. A person still sets every row's values by hand, and
a recommended coverage basis is never put into the row. Test:
`test_a_generate_with_recommendations_writes_only_its_job_and_its_record`
(tests/test_recommendations.py).

**A row with no entry has no recommendation.** That is a row web research
added (a page call returns no recommendation fields yet: the documents
path came first), or a row a person adds afterwards. Rows are matched to
entries by their position in the document call's answer, which
`merge_research` keeps and only appends to.

**An uploaded document is counted as the vendor's, and the upload does not
ask** (Jarrod, 2026-12-30). The screen is "Generate from vendor
documents", so that is the feature's own premise, and each source is
recorded with `vendor_documentation: true`. H5 (provider satisfies, on the
customer's systems, with no verified citation from vendor documentation)
then marks a row that has no verified citation, where counting no upload
as the vendor's left it on every such row. The guard is the same either
way: `provider_satisfies` is not bulk-acceptable (T.3). Two things would
bring the question back: `provider_satisfies` becoming bulk-acceptable
under some condition, or people uploading a customer's own documents into
this flow. Test: `test_an_uploaded_document_is_counted_as_the_vendors`
(tests/test_document_recommendations.py).

**H8 does not count an unanswered coverage basis.** The generate leaves
every crediting row's coverage basis for a person, by design, so that
problem is on most rows of every generate and says nothing about one. H8
is for a row with something wrong: an unknown control, an objective not in
its control, malformed evidence.

**What a screen is given** (`public`) leaves out which pass verified a
citation (`matched_by`). A reviewer is deciding whether the vendor's
documentation supports the claim; which comparison matched is a fact about
the matcher, and there is nothing they would do differently knowing it
(Jarrod, 2026-12-29). It stays in the stored record for whoever later
asks whether seeing through line-break hyphens was sound. Test:
`test_the_screen_is_not_told_which_pass_verified_a_citation`.

**How long a record lives.** It goes with its generate's result
(generate_jobs.py, "How long things live"):

- discarded, replaced by a newer generate, or expired unapplied after 7
  days: deleted, as the result is;
- applied: kept, with `applied_at` and the product set. T.3's provenance
  will name it.

A failed or cancelled generate never had one.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .models import BaselineControl, BaselineRecommendation, Control, Product
from .recommendation_check import (
    HELD_BACK_REASONS,
    CheckedCitation,
    RawRecommendation,
    RowFacts,
    Source,
    held_back,
    verify_citations,
)

_CREDITING = ("shared", "provider_satisfies")
# A coverage basis left for a person is every crediting row of every
# generate, not a fault in one (module docstring).
_NOT_H8 = frozenset({"coverage_basis_unset"})


def check(
    recommendations: Sequence[RawRecommendation],
    sources: Sequence[tuple[str, str]],
    hashes: Mapping[str, str],
) -> dict[str, Any]:
    """Verify every citation against the text of the document it names.
    Pure. Returns plain JSON, kept on the job until its result is
    assembled: `sources` without their text, and one entry per
    recommendation, in order."""
    texts = {name: Source(text=text, vendor_documentation=True) for name, text in sources}
    return {
        "sources": [
            {
                "id": name,
                "kind": "document",
                "sha256": hashes.get(name),
                "chars": len(text),
                "vendor_documentation": True,
            }
            for name, text in sources
        ],
        "entries": [
            {
                "coverage_basis": r.coverage_basis,
                "reasoning": r.reasoning,
                "citations": [asdict(c) for c in verify_citations(r.citations, texts)],
            }
            for r in recommendations
        ],
    }


def _ids(control: Any) -> list[str]:
    if isinstance(control, str):
        return [control]
    return [c for c in control if isinstance(c, str)] if isinstance(control, list) else []


def build_rows(
    *,
    controls: Sequence[Mapping[str, Any]],
    checked: Mapping[str, Any] | None,
    existing: Mapping[str, tuple[str, str | None]],
    research: Mapping[str, Iterable[str]],
    conflict_rows: Iterable[int],
    problem_rows: Iterable[int],
) -> list[dict[str, Any]]:
    """One entry per row the document call recommended for, with its
    held-back reasons. Pure.

    `controls` are the assembled mapping's rows. `existing` is the tool's
    current version, control id to (classification, coverage basis).
    `research` is what web research proposed, control id to
    classifications. `conflict_rows` are the rows `merge_research` flagged
    (research proposed coverage the document disclaims). `problem_rows`
    are rows with a validation problem that counts for H8."""
    entries = list((checked or {}).get("entries") or [])
    conflict_rows, problem_rows = set(conflict_rows), set(problem_rows)
    out: list[dict[str, Any]] = []
    for idx, row in enumerate(controls):
        if idx >= len(entries):
            break
        entry = entries[idx]
        classification = row.get("classification")
        if not isinstance(classification, str):
            continue
        basis = entry.get("coverage_basis") if classification in _CREDITING else None
        citations = tuple(CheckedCitation(**c) for c in entry.get("citations") or [])
        texts = tuple(
            row.get(k) for k in ("note", "provider_contribution", "customer_action", "scope_note")
        )
        control_ids = _ids(row.get("control"))
        found: set[str] = set()
        # A batched row is one decision about several controls, so it is
        # held back if any of them gives a reason.
        for cid in control_ids or [None]:
            was_cls, was_basis = existing.get(cid, (None, None)) if cid else (None, None)
            # A coverage basis means something only on a row that credits
            # coverage, before and after. The column's default sits on
            # every customer_owns row and is not a value anyone chose.
            compare_basis = basis is not None and was_cls in _CREDITING
            proposed = [c for c in research.get(cid, ()) if c != classification] if cid else []
            found.update(
                held_back(
                    RowFacts(
                        recommended_classification=classification,
                        recommended_coverage_basis=basis,
                        citations=citations,
                        document_classification=classification,
                        research_classification=proposed[0] if proposed else None,
                        research_disclaim_conflict=idx in conflict_rows,
                        existing_classification=was_cls,
                        existing_coverage_basis=was_basis if compare_basis else None,
                        row_texts=texts,
                        has_validation_problem=idx in problem_rows,
                    )
                )
            )
        out.append(
            {
                "row_index": idx,
                "control": control_ids,
                "classification": classification,
                "coverage_basis": basis,
                "reasoning": entry.get("reasoning"),
                "citations": [asdict(c) for c in citations],
                "held_back": [code for code in HELD_BACK_REASONS if code in found],
            }
        )
    return out


def h8_rows(row_problems: Iterable[Any]) -> set[int]:
    """The rows whose validation problems count for H8 (module docstring)."""
    return {
        p.row_index
        for p in row_problems
        if p.row_index is not None and p.kind not in _NOT_H8
    }


def existing_values(session: Session, product_key: str) -> dict[str, tuple[str, str | None]]:
    """The tool's current version: control id to (classification, coverage
    basis). Empty for a tool that does not exist yet."""
    product = session.scalars(select(Product).where(Product.key == product_key)).first()
    if product is None or product.current_version_id is None:
        return {}
    rows = session.execute(
        select(Control.control_id, BaselineControl.classification, BaselineControl.coverage_basis)
        .join(Control, Control.id == BaselineControl.control_id)
        .where(BaselineControl.baseline_version_id == product.current_version_id)
    )
    return {cid: (cls, basis) for cid, cls, basis in rows}


def record(
    session: Session,
    *,
    job_id: uuid.UUID,
    product_key: str,
    product_id: uuid.UUID | None,
    route: str,
    model: str,
    run_by: uuid.UUID | None,
    sources: list[dict[str, Any]],
    rows: list[dict[str, Any]],
) -> BaselineRecommendation:
    """Add the record to the session. The caller commits, with the write
    that marks the generate succeeded."""
    rec = BaselineRecommendation(
        id=uuid.uuid4(),
        generate_job_id=job_id,
        product_key=product_key,
        product_id=product_id,
        route=route,
        model=model,
        run_by=run_by,
        sources=sources,
        rows=rows,
    )
    session.add(rec)
    return rec


def for_job(session: Session, job_id: uuid.UUID) -> BaselineRecommendation | None:
    return session.scalars(
        select(BaselineRecommendation).where(BaselineRecommendation.generate_job_id == job_id)
    ).first()


def delete_for_jobs(session: Session, job_ids: Iterable[uuid.UUID]) -> None:
    """A result that is dropped takes its recommendation with it."""
    job_ids = list(job_ids)
    if job_ids:
        session.execute(
            delete(BaselineRecommendation).where(
                BaselineRecommendation.generate_job_id.in_(job_ids)
            )
        )


def mark_applied(session: Session, job_id: uuid.UUID, product_id: uuid.UUID) -> None:
    rec = for_job(session, job_id)
    if rec is not None:
        rec.applied_at = datetime.now(UTC)
        rec.product_id = product_id


def public(rec: BaselineRecommendation) -> dict[str, Any]:
    """The record as a screen is given it: every field but which pass
    verified a citation (module docstring), with each held-back reason's
    sentence beside its code."""
    return {
        "id": str(rec.id),
        "generate_job_id": str(rec.generate_job_id),
        "product_key": rec.product_key,
        "route": rec.route,
        "model": rec.model,
        "created_at": rec.created_at,
        "applied_at": rec.applied_at,
        "sources": rec.sources,
        "rows": [
            {
                **{k: v for k, v in row.items() if k not in ("citations", "held_back")},
                "citations": [
                    {
                        "source": c["source_id"],
                        "quote": c["quote"],
                        "verified": c["outcome"] == "verified",
                        "outcome": c["outcome"],
                        "claimed_label": c["claimed_label"],
                    }
                    for c in row["citations"]
                ],
                "held_back": [
                    {"code": code, "reason": HELD_BACK_REASONS[code]} for code in row["held_back"]
                ],
            }
            for row in rec.rows
        ],
    }
