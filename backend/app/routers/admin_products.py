# noqa: B008
"""Deployment-tier baseline library management (G.9).

Endpoints:
  GET    /admin/products                              Library view
  GET    /admin/products/{product_id}                 Tool detail (baseline mapping, read-only)
  GET    /admin/products/{product_id}/footprint       Which orgs have it, at what status/version
  GET    /admin/products/{product_id}/versions         Every immutable baseline version (item P)
  POST   /admin/products/import/dry-run               Validate + preview a baseline YAML upload
  POST   /admin/products/import/dry-run-structured    Same, JSON body in/out -- no YAML round-trip
  POST   /admin/products/import/apply                 Write a validated import (is_published=False)
  POST   /admin/products/import/from-documents        AI-drafted candidate from vendor documents
  POST   /admin/products/{product_id}/research/suggest-urls
                                                        AI-suggested documentation URLs (proposals
                                                        only)
  POST   /admin/products/{product_id}/research/fetch  Fetch admin-approved URLs, store as
                                                        ProductDocuments
  POST   /admin/products/{product_id}/import/from-documents-with-research
                                                        Re-run ingestion with fetched research
                                                        pages added
  POST   /admin/products/{product_id}/publish         Expose to tenants
  POST   /admin/products/{product_id}/unpublish       Hide from tenants
  GET    /admin/products/{product_id}/documents       List attached documents
  POST   /admin/products/{product_id}/documents       Upload one
  GET    /admin/products/{product_id}/documents/{document_id}/download  Redirect to presigned URL
  DELETE /admin/products/{product_id}/documents/{document_id}  Remove

Role gate: require_role("msp_admin", "consultant_admin"), router-wide,
matching routers/integrations.py exactly -- both are deployment-wide
compliance-data configuration, not identity administration. See this
file's own "Read on consultant_admin" note below for why this one is a
materially stronger version of that same tension, reported rather than
resolved -- the gate is unchanged here on purpose; Jarrod decides.

This screen manages the library only. It never writes OrgProduct --
activation stays exactly where it is (routers/assessments.py,
engine.py:activate_org_product), fired from inside an org. See
ROADMAP.md/docs/PLAN-gui-restructure.md's G.9 entry for the "why not
assignment from here" reasoning.
"""
from __future__ import annotations

import hashlib
import mimetypes
import os
import shutil
import tempfile
import uuid
from datetime import datetime
from typing import Any

import yaml as _yaml
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from .. import baseline_provenance, generate_jobs, recommendations
from ..ai import get_ai_provider
from ..ai.none_ import NOT_CONFIGURED_MESSAGE, NullProvider
from ..audit import log_event
from ..auth import CurrentUser, actor_type_for, require_role
from ..baseline_import import apply_import as _apply_baseline_import
from ..baseline_import import build_preview, parse_yaml, validate
from ..crypto import CredentialCipherError
from ..db import end_transaction, get_session
from ..importers.document import DocumentIngestError, read_documents
from ..importers.research import (
    MAX_PAGE_CHARS,
    MAX_PAGES_PER_RUN,
    MAX_TOTAL_WEB_CHARS,
    MIN_PAGE_CHARS,
    ResearchIngestError,
    suggest_documentation_urls,
)
from ..models import (
    BaselineControl,
    BaselineEvidenceSpec,
    BaselineGenerateJob,
    Control,
    Framework,
    Product,
    ProductBaselineVersion,
    ProductDocument,
)
from ..routers.evidence import (
    _ALLOWED_EXTENSIONS,
    _ALLOWED_MIME_TYPES,
    _MAX_FILE_BYTES,
    _safe_filename,
    _verify_magic_bytes,
)
from ..seeds.baselines import _FRAMEWORK_KEY, normalize_product_key
from ..storage import StorageClient, download_filename, get_storage_client
from ..web_fetch import extract_web_text, fetch_url_safely

router = APIRouter(
    prefix="/admin/products",
    tags=["admin-products"],
    dependencies=[Depends(require_role("msp_admin", "consultant_admin"))],
)

_VALID_DOCUMENT_KINDS = frozenset({"crm", "baseline_doc", "kb_export", "other"})

# Narrower than routers/evidence.py's general evidence-upload allowlist --
# this endpoint only ever feeds documents to importers/document.py's text
# extraction, which only understands PDF and Word.
_INGEST_ALLOWED_EXTENSIONS = frozenset({".pdf", ".doc", ".docx"})
_INGEST_ALLOWED_MIME_TYPES = frozenset({
    "application/pdf",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
})
_MAX_INGEST_FILES = 2


# ---------------------------------------------------------------------------
# Pydantic schemas
# ---------------------------------------------------------------------------


class ProductLibraryOut(BaseModel):
    id: uuid.UUID
    key: str
    name: str
    provider: str
    category: str
    asset_type: str
    framework_name: str
    is_published: bool
    control_count: int
    objective_count: int
    current_version_number: int | None = None


class EvidenceSpecOut(BaseModel):
    id: uuid.UUID
    artifact_description: str
    evidence_type: str
    kb_reference: str | None


class BaselineControlOut(BaseModel):
    control_id: str
    family: str
    title: str
    objectives: list[str]
    classification: str
    coverage_basis: str
    provider_contribution: str | None
    customer_action: str | None
    note: str | None
    scope_note: str | None
    evidence_specs: list[EvidenceSpecOut]


class ProductDocumentOut(BaseModel):
    id: uuid.UUID
    title: str
    kind: str
    source_docs_ref: str | None
    mime_type: str | None
    file_size_bytes: int | None
    uploaded_at: datetime


class ProductDetailOut(BaseModel):
    id: uuid.UUID
    key: str
    name: str
    provider: str
    category: str
    asset_type: str
    role: str
    assumed_config: list[str]
    is_published: bool
    source_docs: list[str] = Field(default_factory=list)
    # Permanent AI-generation provenance (models.py:Product) -- non-null
    # forever once an ingestion sets them, never cleared by a later
    # hand-edited re-import. See ai_generated_at's own docstring on the
    # model for why this mirrors practitioner_notes_generated_at/_model
    # rather than a dismissible flag.
    ai_generated_at: datetime | None = None
    ai_generated_model: str | None = None
    current_version_number: int | None = None
    baseline_controls: list[BaselineControlOut]
    documents: list[ProductDocumentOut]


class FootprintRowOut(BaseModel):
    org_id: uuid.UUID
    org_name: str
    status: str
    version_number: int | None = None


class VersionOut(BaseModel):
    id: uuid.UUID
    version_number: int
    created_at: datetime
    is_current: bool


class ControlChangeOut(BaseModel):
    control_id: str
    change_type: str
    # Nullable now that build_preview() renders a row for every
    # structurally-parseable entry, not just once the whole file is
    # clean -- an unset/invalid value is exactly what the row exists to
    # surface, not something that's always been decided by the time this
    # is built.
    classification: str | None
    coverage_basis: str | None
    field_diffs: dict[str, list[Any]]


class RowProblemOut(BaseModel):
    row_index: int | None
    field: str | None
    message: str
    kind: str | None = None
    value: str | None = None


class DisclaimFlagOut(BaseModel):
    row_index: int
    message: str
    kind: str = "own_text"


class ImportPreviewOut(BaseModel):
    problems: list[str]
    product_key: str
    product_is_new: bool
    product_name: str
    control_changes: list[ControlChangeOut]
    affected_org_count: int
    affected_org_names: list[str]
    row_problems: list[RowProblemOut] = Field(default_factory=list)
    # Advisory only -- never affects `problems`/whether Apply is enabled.
    # See baseline_import.py:DisclaimFlag's own docstring.
    disclaim_flags: list[DisclaimFlagOut] = Field(default_factory=list)
    # Baseline versioning (roadmap item P) -- see BaselineImportPreview's
    # own docstring in baseline_import.py.
    current_version_number: int | None = None
    next_version_number: int = 1
    has_changes: bool = True
    control_objectives: dict[str, list[str]] = Field(default_factory=dict)


class ImportApplyOut(BaseModel):
    product_id: uuid.UUID
    product_key: str
    baseline_controls: int
    evidence_specs: int
    version_number: int | None = None
    version_created: bool = False
    removed_controls: list[str] = Field(default_factory=list)
    # How the rows just written are recorded as decided: decided_how to a
    # count, "not_recorded" for none (baseline_provenance.py). Empty when
    # no version was written.
    decided: dict[str, int] = Field(default_factory=dict)


class EvidenceDraftOut(BaseModel):
    artifact: str
    type: str
    kb: str | None


class ControlEntryOut(BaseModel):
    row_index: int
    control: list[str]
    classification: str | None
    coverage_basis: str | None
    objectives: list[str]
    provider_contribution: str | None
    customer_action: str | None
    evidence: list[EvidenceDraftOut]
    note: str | None
    scope_note: str | None
    # None = from the uploaded CRM/baseline document(s); a URL = proposed by
    # AI research over that fetched page. See baseline.py:ControlEntry.source.
    source: str | None = None


class ProductMetaOut(BaseModel):
    key: str
    name: str
    provider: str
    category: str
    asset_type: str
    framework: str
    role: str
    assumed_config: list[str] = Field(default_factory=list)
    source_docs: list[str] = Field(default_factory=list)
    ai_generated_at: str | None = None
    ai_generated_model: str | None = None


class ResearchCostOut(BaseModel):
    """§5 -- surfaced so a reviewer sees the cost/latency impact of adding
    research, not just the resulting mapping. `None` on a plain
    (non-research) ingestion -- there is nothing to report."""

    pages_included: int
    total_web_characters: int
    estimated_added_tokens: int
    ai_calls_added: int
    elapsed_seconds: float
    controls_added_from_web: int
    conflicts_flagged: int


class DocumentIngestOut(BaseModel):
    yaml: str
    preview: ImportPreviewOut
    # Full structured shape behind `yaml` -- lets the per-control review
    # table (ToolImportWizard.tsx, documents mode) render/edit rows
    # directly instead of parsing the YAML string itself. `yaml` stays the
    # single thing actually submitted to /import/apply, always
    # re-serialized fresh from whatever was just validated.
    product: ProductMetaOut
    controls: list[ControlEntryOut]
    research: ResearchCostOut | None = None


class UrlSuggestionOut(BaseModel):
    url: str
    rationale: str


class SuggestUrlsOut(BaseModel):
    suggestions: list[UrlSuggestionOut]


class FetchUrlsIn(BaseModel):
    urls: list[str]


class FetchResultOut(BaseModel):
    url: str
    final_url: str
    ok: bool
    title: str | None = None
    characters: int | None = None
    document_id: uuid.UUID | None = None
    error: str | None = None


class FetchUrlsOut(BaseModel):
    results: list[FetchResultOut]
    pages_fetched: int
    total_characters: int
    estimated_added_tokens: int


class PublishOut(BaseModel):
    id: uuid.UUID
    is_published: bool


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _load_framework_and_controls(session: Session) -> tuple[Framework | None, dict[str, Control]]:
    fw = session.scalars(select(Framework).where(Framework.key == _FRAMEWORK_KEY)).first()
    if fw is None:
        return None, {}
    ctrl_lookup = {
        c.control_id: c
        for c in session.scalars(select(Control).where(Control.framework_id == fw.id))
    }
    return fw, ctrl_lookup


def _document_out(d: ProductDocument) -> ProductDocumentOut:
    return ProductDocumentOut(
        id=d.id,
        title=d.title,
        kind=d.kind,
        source_docs_ref=d.source_docs_ref,
        mime_type=d.mime_type,
        file_size_bytes=d.file_size_bytes,
        uploaded_at=d.uploaded_at,
    )


def _get_product(session: Session, product_id: uuid.UUID) -> Product:
    product = session.get(Product, product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="Product not found")
    return product


# ---------------------------------------------------------------------------
# Library view
# ---------------------------------------------------------------------------


@router.get("", response_model=list[ProductLibraryOut])
def list_products(session: Session = Depends(get_session)) -> list[ProductLibraryOut]:
    products = session.scalars(select(Product).order_by(Product.name)).all()
    if not products:
        return []
    fw_names = {
        f.id: f.name
        for f in session.scalars(
            select(Framework).where(Framework.id.in_({p.framework_id for p in products}))
        )
    }
    # Scoped to each product's CURRENT version only (roadmap item P) --
    # product_id alone would sum every historical version's rows too once
    # a product has been reimported more than once.
    current_version_ids = [p.current_version_id for p in products if p.current_version_id]
    control_counts: dict[uuid.UUID, int] = {}
    objective_counts: dict[uuid.UUID, int] = {}
    if current_version_ids:
        control_counts = dict(
            session.execute(
                select(BaselineControl.product_id, func.count())
                .where(BaselineControl.baseline_version_id.in_(current_version_ids))
                .group_by(BaselineControl.product_id)
            ).all()
        )
        objective_counts = dict(
            session.execute(
                select(
                    BaselineControl.product_id,
                    func.coalesce(
                        func.sum(func.jsonb_array_length(BaselineControl.objectives)), 0
                    ),
                )
                .where(BaselineControl.baseline_version_id.in_(current_version_ids))
                .group_by(BaselineControl.product_id)
            ).all()
        )
    version_numbers: dict[uuid.UUID, int] = {}
    if current_version_ids:
        for pbv_id, num in session.execute(
            select(ProductBaselineVersion.id, ProductBaselineVersion.version_number).where(
                ProductBaselineVersion.id.in_(current_version_ids)
            )
        ).all():
            version_numbers[pbv_id] = num
    return [
        ProductLibraryOut(
            id=p.id,
            key=p.key,
            name=p.name,
            provider=p.provider,
            category=p.category,
            asset_type=p.asset_type,
            framework_name=fw_names.get(p.framework_id, ""),
            is_published=p.is_published,
            control_count=control_counts.get(p.id, 0),
            objective_count=int(objective_counts.get(p.id, 0)),
            current_version_number=(
                version_numbers.get(p.current_version_id) if p.current_version_id else None
            ),
        )
        for p in products
    ]


# ---------------------------------------------------------------------------
# Baseline generates as jobs (generate_jobs.py, 2026-12-02). Declared before
# GET /{product_id}, which would otherwise read "generate-jobs" as an id.
# ---------------------------------------------------------------------------


class GenerateJobOut(BaseModel):
    id: uuid.UUID
    kind: str
    product_key: str
    product_id: uuid.UUID | None
    status: str
    step_label: str | None
    steps_done: int
    steps_total: int
    error: str | None
    failed_step: str | None
    # Earlier runs of this job, oldest first: {started_at, finished_at,
    # error, failed_step}.
    attempts: list[dict[str, Any]]
    input_names: list[str]
    inputs_kept: bool
    retryable: bool
    started_by_name: str | None
    created_at: datetime
    queued_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    closed_at: datetime | None
    cancel_requested: bool
    # When the hourly sweep will close it (generate_jobs.expires_at), so the
    # screen can say how long a result or a failed job's inputs are kept.
    expires_at: datetime | None
    # Present on a succeeded job only: what the route returned before.
    result: DocumentIngestOut | None = None


def _started_by_name(session: Session, user_id: uuid.UUID | None) -> str | None:
    """The starter's name across orgs (migration 0033's definer: the user
    table is RLS'd to the viewer's org, and this screen is deployment-wide)."""
    if user_id is None:
        return None
    row = session.execute(
        text("SELECT display_name, deleted_at FROM auth.resolve_user_identity(:id)"),
        {"id": user_id},
    ).first()
    if row is None:
        return "a deleted account"
    if row.deleted_at is not None:
        return "an anonymized account"
    return row.display_name


def _job_out(
    session: Session, job: BaselineGenerateJob, *, with_result: bool = True
) -> GenerateJobOut:
    return GenerateJobOut(
        id=job.id,
        kind=job.kind,
        product_key=job.product_key,
        product_id=job.product_id,
        status=job.status,
        step_label=job.step_label,
        steps_done=job.steps_done,
        steps_total=job.steps_total,
        error=job.error,
        failed_step=job.failed_step,
        attempts=list(job.attempts or []),
        input_names=[i["name"] for i in job.inputs or []],
        inputs_kept=bool(job.inputs) and job.inputs_deleted_at is None,
        retryable=generate_jobs.retryable(job),
        started_by_name=_started_by_name(session, job.started_by),
        created_at=job.created_at,
        queued_at=job.queued_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
        closed_at=job.closed_at,
        cancel_requested=job.cancel_requested_at is not None,
        expires_at=generate_jobs.expires_at(job),
        result=(
            DocumentIngestOut.model_validate(job.result)
            if with_result and job.status == "succeeded" and job.result
            else None
        ),
    )


def _in_progress_message(session: Session, job: BaselineGenerateJob) -> str:
    who = _started_by_name(session, job.started_by) or "someone"
    when = job.created_at.strftime("%Y-%m-%d %H:%M UTC")
    return (
        f"A generate for {job.product_key} is already {job.status}, started by {who} "
        f"at {when}. Open it from Library > Tools, or cancel it there, before starting another."
    )


def _get_job(session: Session, job_id: uuid.UUID) -> BaselineGenerateJob:
    job = session.get(BaselineGenerateJob, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Generate not found.")
    return job


def _audit_job(
    session: Session,
    job: BaselineGenerateJob,
    action: str,
    current_user: CurrentUser,
    after: dict[str, Any] | None = None,
) -> None:
    log_event(
        session,
        org_id=None,
        action=action,
        entity_type="baseline_generate_job",
        entity_id=job.id,
        after_value={"product_key": job.product_key, "status": job.status, **(after or {})},
        context={"via": "api"},
        actor=str(current_user.id),
        actor_type=actor_type_for(current_user),
    )


@router.get("/generate-jobs", response_model=list[GenerateJobOut])
def list_generate_jobs(session: Session = Depends(get_session)) -> list[GenerateJobOut]:
    """Every generate a person may still act on: queued, running, or
    finished and neither applied, discarded, replaced nor expired. Without
    results; open one for its result."""
    jobs = session.scalars(
        select(BaselineGenerateJob)
        .where(BaselineGenerateJob.status.in_(generate_jobs.LIVE))
        .order_by(BaselineGenerateJob.created_at.desc(), BaselineGenerateJob.id)
    ).all()
    return [_job_out(session, j, with_result=False) for j in jobs]


@router.get("/generate-jobs/{job_id}", response_model=GenerateJobOut)
def get_generate_job(job_id: uuid.UUID, session: Session = Depends(get_session)) -> GenerateJobOut:
    return _job_out(session, _get_job(session, job_id))


@router.post("/generate-jobs/{job_id}/cancel", response_model=GenerateJobOut)
def cancel_generate_job(
    job_id: uuid.UUID,
    session: Session = Depends(get_session),
    storage: StorageClient = Depends(get_storage_client),
    current_user: CurrentUser = Depends(require_role("msp_admin", "consultant_admin")),
) -> GenerateJobOut:
    """Queued: cancelled now, and its inputs deleted. Running: the worker
    stops before its next model call; one already sent runs to its end."""
    job = _get_job(session, job_id)
    try:
        generate_jobs.cancel(session, storage, job)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    _audit_job(session, job, "baseline_generate.cancel", current_user)
    session.commit()
    if job.status == "cancelled":
        generate_jobs.delete_inputs(session, storage, job)
        session.commit()
    return _job_out(session, job)


@router.post("/generate-jobs/{job_id}/retry", response_model=GenerateJobOut)
def retry_generate_job(
    job_id: uuid.UUID,
    session: Session = Depends(get_session),
    current_user: CurrentUser = Depends(require_role("msp_admin", "consultant_admin")),
) -> GenerateJobOut:
    """Queue a failed generate again with its stored inputs. It resumes
    after the last model call that finished, so none is paid for twice."""
    job = _get_job(session, job_id)
    try:
        generate_jobs.retry(session, job)
    except generate_jobs.GenerateInProgress as exc:
        raise HTTPException(
            status_code=409,
            detail={"message": _in_progress_message(session, exc.job), "job_id": str(exc.job.id)},
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    _audit_job(
        session, job, "baseline_generate.retry", current_user, {"attempt": len(job.attempts) + 1}
    )
    session.commit()
    return _job_out(session, job)


@router.post("/generate-jobs/{job_id}/discard", response_model=GenerateJobOut)
def discard_generate_job(
    job_id: uuid.UUID,
    session: Session = Depends(get_session),
    storage: StorageClient = Depends(get_storage_client),
    current_user: CurrentUser = Depends(require_role("msp_admin", "consultant_admin")),
) -> GenerateJobOut:
    """Drop a finished generate's result, and its inputs if any are kept."""
    job = _get_job(session, job_id)
    try:
        generate_jobs.discard(session, job)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    _audit_job(session, job, "baseline_generate.discard", current_user)
    session.commit()
    generate_jobs.delete_inputs(session, storage, job)
    session.commit()
    return _job_out(session, job)


class RecommendedCitationOut(BaseModel):
    source: str
    quote: str
    # True only when the code found the quote in the source it names.
    verified: bool
    outcome: str
    # The model's own label for what the passage describes. A claim.
    claimed_label: str | None


class HeldBackOut(BaseModel):
    code: str
    reason: str


class RecommendedRowOut(BaseModel):
    row_index: int
    control: list[str]
    classification: str
    coverage_basis: str | None
    reasoning: str | None
    citations: list[RecommendedCitationOut]
    held_back: list[HeldBackOut]


class RecommendationOut(BaseModel):
    id: uuid.UUID
    generate_job_id: uuid.UUID
    product_key: str
    route: str
    model: str
    created_at: datetime
    applied_at: datetime | None
    sources: list[dict[str, Any]]
    rows: list[RecommendedRowOut]


@router.get("/generate-jobs/{job_id}/recommendation", response_model=RecommendationOut)
def get_generate_job_recommendation(
    job_id: uuid.UUID, session: Session = Depends(get_session)
) -> RecommendationOut:
    """What the generate recommended for each row, and what the code found
    when it checked each citation (recommendations.py). A row absent from
    `rows` had no recommendation. Reading it changes nothing, and nothing
    is accepted from it yet (Tool Import T.3). 404 when the generate has
    none: it has not succeeded, its result was dropped, or it ran before
    recommendations existed."""
    _get_job(session, job_id)
    rec = recommendations.for_job(session, job_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="This generate has no recommendation.")
    return RecommendationOut(**recommendations.public(rec))


@router.get("/{product_id}", response_model=ProductDetailOut)
def get_product_detail(
    product_id: uuid.UUID, session: Session = Depends(get_session)
) -> ProductDetailOut:
    product = _get_product(session, product_id)
    current_version_number: int | None = None
    bcs: list[BaselineControl] = []
    if product.current_version_id is not None:
        current_version = session.get(ProductBaselineVersion, product.current_version_id)
        current_version_number = current_version.version_number if current_version else None
        bcs = session.scalars(
            select(BaselineControl).where(
                BaselineControl.baseline_version_id == product.current_version_id
            )
        ).all()
    controls = {
        c.id: c
        for c in session.scalars(
            select(Control).where(Control.id.in_({bc.control_id for bc in bcs}))
        )
    } if bcs else {}
    specs_by_bc: dict[uuid.UUID, list[BaselineEvidenceSpec]] = {}
    if bcs:
        for spec in session.scalars(
            select(BaselineEvidenceSpec).where(
                BaselineEvidenceSpec.baseline_control_id.in_([bc.id for bc in bcs])
            )
        ):
            specs_by_bc.setdefault(spec.baseline_control_id, []).append(spec)
    docs = session.scalars(
        select(ProductDocument)
        .where(ProductDocument.product_id == product_id)
        .order_by(ProductDocument.uploaded_at)
    ).all()

    def _sort_key(bc: BaselineControl) -> str:
        ctrl = controls.get(bc.control_id)
        return ctrl.control_id if ctrl else ""

    baseline_out = []
    for bc in sorted(bcs, key=_sort_key):
        ctrl = controls.get(bc.control_id)
        baseline_out.append(
            BaselineControlOut(
                control_id=ctrl.control_id if ctrl else str(bc.control_id),
                family=ctrl.family if ctrl else "",
                title=ctrl.title if ctrl else "",
                objectives=bc.objectives or [],
                classification=bc.classification,
                coverage_basis=bc.coverage_basis,
                provider_contribution=bc.provider_contribution,
                customer_action=bc.customer_action,
                note=bc.note,
                scope_note=bc.scope_note,
                evidence_specs=[
                    EvidenceSpecOut(
                        id=s.id,
                        artifact_description=s.artifact_description,
                        evidence_type=s.evidence_type,
                        kb_reference=s.kb_reference,
                    )
                    for s in specs_by_bc.get(bc.id, [])
                ],
            )
        )

    return ProductDetailOut(
        id=product.id,
        key=product.key,
        name=product.name,
        provider=product.provider,
        category=product.category,
        asset_type=product.asset_type,
        role=product.role,
        assumed_config=product.assumed_config or [],
        is_published=product.is_published,
        source_docs=product.source_docs or [],
        ai_generated_at=product.ai_generated_at,
        ai_generated_model=product.ai_generated_model,
        current_version_number=current_version_number,
        baseline_controls=baseline_out,
        documents=[_document_out(d) for d in docs],
    )


@router.get("/{product_id}/footprint", response_model=list[FootprintRowOut])
def get_product_footprint(
    product_id: uuid.UUID, session: Session = Depends(get_session)
) -> list[FootprintRowOut]:
    """Cross-org read via auth.product_deployment_footprint() (migration
    0037) -- org_product carries RLS, and this view's whole point is
    seeing every org's row for one product in a single query, which no
    per-request app.current_org value can express. Same SECURITY DEFINER
    pattern as M.2/M.5.
    """
    _get_product(session, product_id)
    rows = session.execute(
        text(
            "SELECT org_id, org_name, status, version_number "
            "FROM auth.product_deployment_footprint(:pid)"
        ),
        {"pid": product_id},
    ).all()
    return [
        FootprintRowOut(
            org_id=r.org_id, org_name=r.org_name, status=r.status, version_number=r.version_number
        )
        for r in rows
    ]


@router.get("/{product_id}/versions", response_model=list[VersionOut])
def list_product_versions(
    product_id: uuid.UUID, session: Session = Depends(get_session)
) -> list[VersionOut]:
    """Baseline versioning (roadmap item P): every immutable version this
    product has ever had, newest first -- what a move-version action
    (routers/assessments.py's /move-version) picks a target_version_id
    from, and what an admin reviewing footprint/versions together answers
    "which tenants are on which version" from.
    """
    product = _get_product(session, product_id)
    versions = session.scalars(
        select(ProductBaselineVersion)
        .where(ProductBaselineVersion.product_id == product_id)
        .order_by(ProductBaselineVersion.version_number.desc())
    ).all()
    return [
        VersionOut(
            id=v.id,
            version_number=v.version_number,
            created_at=v.created_at,
            is_current=v.id == product.current_version_id,
        )
        for v in versions
    ]


# ---------------------------------------------------------------------------
# Import: dry-run (no writes) then apply (revalidated, then written)
# ---------------------------------------------------------------------------


def _empty_preview(problem: str) -> ImportPreviewOut:
    return ImportPreviewOut(
        problems=[problem],
        product_key="",
        product_is_new=True,
        product_name="",
        control_changes=[],
        affected_org_count=0,
        affected_org_names=[],
        current_version_number=None,
        next_version_number=1,
        has_changes=False,
    )


@router.post("/import/dry-run", response_model=ImportPreviewOut)
def import_dry_run(
    file: UploadFile = File(...), session: Session = Depends(get_session)
) -> ImportPreviewOut:
    raw = file.file.read()
    data, err = parse_yaml(raw)
    if err:
        return _empty_preview(err)

    fw, ctrl_lookup = _load_framework_and_controls(session)
    if fw is None:
        return _empty_preview(
            f"Framework '{_FRAMEWORK_KEY}' not found -- run 'wingrc seed-catalog' first."
        )

    preview = build_preview(session, data, ctrl_lookup)
    return _preview_out(preview)


@router.post("/import/apply", response_model=ImportApplyOut, status_code=201)
def import_apply(
    file: UploadFile = File(...),
    generate_job_id: str = Form(""),
    decisions: str = Form(""),
    session: Session = Depends(get_session),
    storage: StorageClient = Depends(get_storage_client),
    current_user: CurrentUser = Depends(require_role("msp_admin", "consultant_admin")),
) -> ImportApplyOut:
    """Revalidates before writing -- see baseline_import.py's module
    docstring for why this isn't a formality (dry-run and apply are two
    independent stateless calls; nothing ties apply to a prior dry-run
    having actually happened).

    `generate_job_id` names the generate the reviewed YAML came from, if
    any. Applying closes it: a documents generate's inputs become the
    tool's attached documents, as the wizard's own upload made them
    before, and the job's copies are deleted (generate_jobs.py). The YAML
    applied is the reviewed one, never the job's stored result.

    `decisions` says, row by row, how the row was decided
    (baseline_provenance.py, Tool Import T.3). The server checks each
    claim against the recommendation it holds for the named generate and
    refuses the apply, writing nothing, when one does not hold: a 422
    whose detail lists each refused row with its reason. Who decided is
    the session's user, never a field in the body.
    """
    job: BaselineGenerateJob | None = None
    if generate_job_id.strip():
        try:
            job = _get_job(session, uuid.UUID(generate_job_id.strip()))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Invalid generate_job_id.") from exc
        if job.status != "succeeded":
            raise HTTPException(
                status_code=409,
                detail=f"That generate is {job.status}, so it cannot be applied.",
            )
    raw = file.file.read()
    data, err = parse_yaml(raw)
    if err:
        raise HTTPException(status_code=422, detail=err)

    fw, ctrl_lookup = _load_framework_and_controls(session)
    if fw is None:
        raise HTTPException(
            status_code=409,
            detail=f"Framework '{_FRAMEWORK_KEY}' not found -- run 'wingrc seed-catalog' first.",
        )

    problems = validate(session, data, ctrl_lookup)
    if problems:
        raise HTTPException(status_code=422, detail={"problems": problems})
    if job is not None:
        try:
            applying_key = normalize_product_key(str((data.get("product") or {}).get("key") or ""))
        except ValueError:
            applying_key = ""
        if applying_key != job.product_key:
            raise HTTPException(
                status_code=422,
                detail=f"That generate was for {job.product_key}, "
                f"not {applying_key or 'this key'}.",
            )

    try:
        claims = baseline_provenance.parse_claims(decisions)
    except baseline_provenance.ClaimsError as exc:
        raise HTTPException(status_code=422, detail={"problems": [str(exc)]}) from exc
    rec = recommendations.for_job(session, job.id) if job is not None else None
    row_decisions, refused, claim_problems = baseline_provenance.decide(
        controls=[c for c in (data.get("controls") or []) if isinstance(c, dict)],
        claims=claims,
        from_generate=job is not None,
        recommendation_id=rec.id if rec is not None else None,
        recommended_rows=rec.rows if rec is not None else None,
    )
    if refused or claim_problems:
        raise HTTPException(
            status_code=422,
            detail={
                "problems": claim_problems
                + [
                    f"Row {r.row_index + 1} ({', '.join(r.control) or 'no control'}): {r.reason}"
                    + (
                        " " + " ".join(recommendations.HELD_BACK_REASONS[c] for c in r.held_back)
                        if r.held_back
                        else ""
                    )
                    for r in refused
                ],
                "refused": [
                    {
                        "row_index": r.row_index,
                        "control": list(r.control),
                        "code": r.code,
                        "reason": r.reason,
                        "held_back": [
                            {"code": c, "reason": recommendations.HELD_BACK_REASONS[c]}
                            for c in r.held_back
                        ],
                    }
                    for r in refused
                ],
            },
        )

    result = _apply_baseline_import(
        session, data, ctrl_lookup, fw, decisions=row_decisions, decided_by=current_user.id
    )
    # Looked up by the normalized key _seed_product actually wrote under,
    # not the raw data["product"]["key"] -- they can differ only in case
    # (e.g. "DattoRMM" normalizes to "dattormm"), but an exact-match .one()
    # against the raw value would 500 (NoResultFound) whenever they do.
    product = session.scalars(
        select(Product).where(Product.key == result["product_key"])
    ).one()

    log_event(
        session,
        org_id=None,
        action="product.import",
        entity_type="product",
        entity_id=product.id,
        after_value={
            "key": product.key,
            "baseline_controls": result["baseline_controls"],
            "evidence_specs": result["evidence_specs"],
            "is_published": product.is_published,
            # Baseline versioning (roadmap item P): the "what changed
            # between version N and N+1, when, and who applied it" answer
            # lives here rather than a parallel record -- see
            # ProductBaselineVersion's own docstring.
            "version_number": result["version_number"],
            "version_created": result["version_created"],
            "removed_controls": result["removed"],
            # How the rows written are recorded as decided, and against
            # which recommendation (baseline_provenance.py).
            "decided": result["decided"],
            "recommendation_id": str(rec.id) if rec is not None else None,
        },
        context={"via": "api"},
        actor=str(current_user.id),
        actor_type=actor_type_for(current_user),
    )
    if job is not None:
        docs = generate_jobs.take_inputs_for_apply(session, storage, job, product.id)
        for doc in docs:
            log_event(
                session,
                org_id=None,
                action="product_document.upload",
                entity_type="product_document",
                entity_id=doc.id,
                after_value={
                    "product_id": str(product.id), "title": doc.title, "kind": doc.kind,
                    "from_generate": str(job.id),
                },
                context={"via": "api"},
                actor=str(current_user.id),
                actor_type=actor_type_for(current_user),
            )
        _audit_job(
            session, job, "baseline_generate.applied", current_user,
            {"documents_attached": [str(d.id) for d in docs]},
        )
    session.commit()
    if job is not None:
        generate_jobs.delete_inputs(session, storage, job)
        session.commit()
    return ImportApplyOut(
        product_id=product.id,
        product_key=product.key,
        baseline_controls=result["baseline_controls"],
        evidence_specs=result["evidence_specs"],
        version_number=result["version_number"],
        version_created=result["version_created"],
        removed_controls=result["removed"],
        decided=result["decided"],
    )


def _preview_out(preview) -> ImportPreviewOut:
    return ImportPreviewOut(
        problems=preview.problems,
        product_key=preview.product_key,
        product_is_new=preview.product_is_new,
        product_name=preview.product_name,
        control_changes=[
            ControlChangeOut(
                control_id=c.control_id,
                change_type=c.change_type,
                classification=c.classification,
                coverage_basis=c.coverage_basis,
                field_diffs={k: list(v) for k, v in c.field_diffs.items()},
            )
            for c in preview.control_changes
        ],
        affected_org_count=preview.affected_org_count,
        affected_org_names=preview.affected_org_names,
        row_problems=[
            RowProblemOut(
                row_index=p.row_index, field=p.field, message=p.message,
                kind=p.kind, value=p.value,
            )
            for p in preview.row_problems
        ],
        disclaim_flags=[
            DisclaimFlagOut(row_index=f.row_index, message=f.message, kind=f.kind)
            for f in preview.disclaim_flags
        ],
        current_version_number=preview.current_version_number,
        next_version_number=preview.next_version_number,
        has_changes=preview.has_changes,
        control_objectives=preview.control_objectives,
    )


def _product_meta_out(pd: dict[str, Any]) -> ProductMetaOut:
    def _str_list(v: Any) -> list[str]:
        return [str(x) for x in v] if isinstance(v, list) else []

    return ProductMetaOut(
        key=str(pd.get("key") or ""),
        name=str(pd.get("name") or ""),
        provider=str(pd.get("provider") or ""),
        category=str(pd.get("category") or ""),
        asset_type=str(pd.get("asset_type") or ""),
        framework=str(pd.get("framework") or ""),
        role=str(pd.get("role") or ""),
        assumed_config=_str_list(pd.get("assumed_config")),
        source_docs=_str_list(pd.get("source_docs")),
        ai_generated_at=pd.get("ai_generated_at"),
        ai_generated_model=pd.get("ai_generated_model"),
    )


def _control_rows_out(rows: list) -> list[ControlEntryOut]:
    return [
        ControlEntryOut(
            row_index=r.row_index,
            control=r.control,
            classification=r.classification,
            coverage_basis=r.coverage_basis,
            objectives=r.objectives,
            provider_contribution=r.provider_contribution,
            customer_action=r.customer_action,
            evidence=[
                EvidenceDraftOut(artifact=e.artifact, type=e.type, kb=e.kb) for e in r.evidence
            ],
            note=r.note,
            scope_note=r.scope_note,
            source=r.source,
        )
        for r in rows
    ]


@router.post("/import/dry-run-structured", response_model=DocumentIngestOut)
def import_dry_run_structured(
    body: dict[str, Any], session: Session = Depends(get_session)
) -> DocumentIngestOut:
    """Structured counterpart to /import/dry-run and the tail of
    /import/from-documents below -- takes the same {"product": {...},
    "controls": [...]} shape as a JSON body instead of a YAML file, so the
    per-control review table (ToolImportWizard.tsx, documents mode) can
    re-validate edits made row-by-row without the frontend ever having to
    parse or serialize YAML itself. Writes nothing, same as dry-run.

    Deliberately NOT a strict Pydantic body: build_preview()/validate()
    already turn a malformed shape into a reportable problem string, and a
    strict schema here would instead hard-422 on exactly the malformed
    shapes (a bad classification value, a missing evidence artifact) this
    endpoint exists to gracefully describe row-by-row instead.
    """
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="Body must be a JSON object.")

    fw, ctrl_lookup = _load_framework_and_controls(session)
    if fw is None:
        raise HTTPException(
            status_code=409,
            detail=f"Framework '{_FRAMEWORK_KEY}' not found -- run 'wingrc seed-catalog' first.",
        )

    preview = build_preview(session, body, ctrl_lookup)
    pd = body.get("product") if isinstance(body.get("product"), dict) else {}
    return DocumentIngestOut(
        yaml=_yaml.safe_dump(body, sort_keys=False),
        preview=_preview_out(preview),
        product=_product_meta_out(pd),
        controls=_control_rows_out(preview.control_rows),
    )


def _read_ingest_files(files: list[UploadFile]) -> list[tuple[str, str, bytes]]:
    """Each upload checked as before (extension, size, declared type, magic
    bytes), returned as (name, mime, bytes). Two uploads sharing a name are
    kept apart: the importer's messages and the YAML's source_docs name a
    file by its name, and a reviewer must be able to tell which failed."""
    out: list[tuple[str, str, bytes]] = []
    used_names: set[str] = set()
    for f in files:
        raw_name = _safe_filename(f.filename or "upload")
        if raw_name in used_names:
            stem, dupe_ext = os.path.splitext(raw_name)
            raw_name = f"{stem}-{sum(1 for n in used_names if n.startswith(stem))}{dupe_ext}"
        used_names.add(raw_name)
        ext = os.path.splitext(raw_name)[1].lower()
        if ext not in _INGEST_ALLOWED_EXTENSIONS:
            raise HTTPException(
                status_code=415,
                detail=(
                    f"File extension {ext!r} not permitted. "
                    f"Allowed: {sorted(_INGEST_ALLOWED_EXTENSIONS)}"
                ),
            )
        data = f.file.read()
        if len(data) > _MAX_FILE_BYTES:
            raise HTTPException(status_code=413, detail="File exceeds 50 MB limit")
        mime = f.content_type or mimetypes.guess_type(raw_name)[0] or "application/octet-stream"
        if mime not in _INGEST_ALLOWED_MIME_TYPES:
            raise HTTPException(
                status_code=415,
                detail=(
                    f"Content-Type {mime!r} not permitted. "
                    f"Allowed: {sorted(_INGEST_ALLOWED_MIME_TYPES)}"
                ),
            )
        if not _verify_magic_bytes(data, mime):
            raise HTTPException(
                status_code=415,
                detail=f"File bytes do not match declared Content-Type {mime!r}",
            )
        out.append((raw_name, mime, data))
    _refuse_unreadable(out)
    return out


def _refuse_unreadable(files: list[tuple[str, str, bytes]]) -> None:
    """Extract the text now, as the job will: a corrupt, encrypted or
    image-only document is refused at once and for free, naming the file,
    rather than queued to fail in the worker."""
    tmp_dir = tempfile.mkdtemp()
    try:
        paths = []
        for name, _mime, data in files:
            path = os.path.join(tmp_dir, name)
            with open(path, "wb") as fh:
                fh.write(data)
            paths.append(path)
        try:
            read_documents(*paths)
        except DocumentIngestError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _require_ai_provider(session: Session) -> None:
    """Refuse before anything is stored when no model can be called: free
    and at once, rather than a job that fails on its first step."""
    try:
        provider = get_ai_provider(session)
    except CredentialCipherError as exc:
        # A deployment-level key problem (WINGRC_CREDENTIAL_ENCRYPTION_KEYS
        # missing or rotated away from what encrypted the credential): an
        # operator's fault, not something a reviewer fixes.
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except RuntimeError as exc:
        # The stored config is unusable (ai/__init__.py's state 3).
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if isinstance(provider, NullProvider):
        raise HTTPException(status_code=422, detail=NOT_CONFIGURED_MESSAGE)


def _start_generate(
    session: Session,
    storage: StorageClient,
    current_user: CurrentUser,
    **kwargs: Any,
) -> GenerateJobOut:
    try:
        job, replaced = generate_jobs.enqueue(
            session, storage, started_by=current_user.id, **kwargs
        )
    except generate_jobs.GenerateInProgress as exc:
        raise HTTPException(
            status_code=409,
            detail={"message": _in_progress_message(session, exc.job), "job_id": str(exc.job.id)},
        ) from exc
    log_event(
        session,
        org_id=None,
        action="baseline_generate.start",
        entity_type="baseline_generate_job",
        entity_id=job.id,
        after_value={
            "kind": job.kind,
            "product_key": job.product_key,
            "inputs": [i["name"] for i in job.inputs],
            "steps_total": job.steps_total,
            "replaced": [str(r.id) for r in replaced],
        },
        context={"via": "api"},
        actor=str(current_user.id),
        actor_type=actor_type_for(current_user),
    )
    for old in replaced:
        log_event(
            session,
            org_id=None,
            action="baseline_generate.replaced",
            entity_type="baseline_generate_job",
            entity_id=old.id,
            after_value={"replaced_by": str(job.id)},
            context={"via": "api"},
            actor=str(current_user.id),
            actor_type=actor_type_for(current_user),
        )
    session.commit()
    for old in replaced:
        generate_jobs.delete_inputs(session, storage, old)
    session.commit()
    return _job_out(session, job)


@router.post("/import/from-documents", response_model=GenerateJobOut, status_code=202)
def import_from_documents(
    files: list[UploadFile] = File(...),
    product_key: str = Form(...),
    category: str = Form("ESP"),
    asset_type: str = Form("SPA"),
    framework: str = Form("NIST 800-171 Rev 2 / CMMC L2"),
    session: Session = Depends(get_session),
    storage: StorageClient = Depends(get_storage_client),
    current_user: CurrentUser = Depends(require_role("msp_admin", "consultant_admin")),
) -> GenerateJobOut:
    """Start a generate of a baseline from 1-2 vendor documents, run by the
    worker (generate_jobs.py), and return the job at once. The result is
    the same dry-run preview this route returned before 2026-12-02, read
    from `GET /admin/products/generate-jobs/{job_id}`; nothing is written
    to the library until /import/apply, which still forces
    is_published=False.

    coverage_basis is deliberately left unset by the ingestion pipeline for
    every provider_satisfies/shared entry, so the preview always reports a
    problem for those until a reviewer sets it -- see
    baseline.py:ControlEntry.coverage_basis's docstring.
    """
    if not (1 <= len(files) <= _MAX_INGEST_FILES):
        raise HTTPException(
            status_code=422,
            detail=f"Upload 1 to {_MAX_INGEST_FILES} documents (CRM and/or MSP baseline).",
        )
    if not product_key.strip():
        raise HTTPException(status_code=422, detail="product_key is required.")
    try:
        product_key = normalize_product_key(product_key)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    read = _read_ingest_files(files)
    _require_ai_provider(session)
    existing = session.scalars(select(Product).where(Product.key == product_key)).first()
    return _start_generate(
        session,
        storage,
        current_user,
        kind="documents",
        product_key=product_key,
        product_id=existing.id if existing else None,
        params={"category": category, "asset_type": asset_type, "framework": framework},
        files=read,
        steps_total=1,
    )


# ---------------------------------------------------------------------------
# AI research of vendor platform documentation (2026-09-17)
#
# Scoped to an EXISTING product only (product_id required), not the
# from-scratch new-product flow above -- ProductDocument.product_id is a
# real, NOT NULL foreign key, and there is no product row yet for a fetched
# page to attach to before the very first Apply of a brand-new product.
# Extending this to new-product creation would mean either inventing an
# orphan/pending-document concept or deferring attachment to apply-time the
# way ingestFiles already are in the frontend (ToolImportWizard.tsx) -- a
# reasonable follow-up, out of scope here. This also matches the ticket's
# own real verification target exactly: re-running research against an
# EXISTING product (datto-rmm).
#
# Propose -> approve -> fetch (§1): suggest_documentation_urls() only ever
# proposes; nothing is fetched until an admin calls /research/fetch with an
# explicit approved list (which may include URLs the admin typed in
# directly -- suggestion and approval are deliberately two different
# calls, never a "trust what was suggested" shortcut).
# ---------------------------------------------------------------------------


@router.post("/{product_id}/research/suggest-urls", response_model=SuggestUrlsOut)
def suggest_research_urls(
    product_id: uuid.UUID, session: Session = Depends(get_session)
) -> SuggestUrlsOut:
    """Ask the AI for candidate documentation URLs for this product --
    proposals only. Nothing is fetched here; see /research/fetch."""
    product = _get_product(session, product_id)
    try:
        ai_provider = get_ai_provider(session)
    except CredentialCipherError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    end_transaction(session)

    try:
        suggestions = suggest_documentation_urls(
            product_name=product.name, provider=product.provider, ai_provider=ai_provider
        )
    except ResearchIngestError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return SuggestUrlsOut(
        suggestions=[UrlSuggestionOut(url=s.url, rationale=s.rationale) for s in suggestions]
    )


@router.post("/{product_id}/research/fetch", response_model=FetchUrlsOut)
def fetch_research_urls(
    product_id: uuid.UUID,
    body: FetchUrlsIn,
    session: Session = Depends(get_session),
    storage: StorageClient = Depends(get_storage_client),
    current_user: CurrentUser = Depends(require_role("msp_admin", "consultant_admin")),
) -> FetchUrlsOut:
    """Fetch every URL in `body.urls` -- and ONLY those; no crawling, no
    following links found in a fetched page's own content (see
    web_fetch.py's module docstring for the full SSRF defense this runs
    under) -- and store each successful one as a real ProductDocument
    (kind='web_research'), exactly like an uploaded file, so a compliance
    claim sourced from it is reproducible later even if the live page
    changes.

    §5: caps the page count per call and reports total size/estimated
    token cost in the response BEFORE any ingestion AI call is ever made --
    fetching costs nothing but a few HTTP requests; only the subsequent
    /import/from-documents-with-research call spends API budget.
    """
    _get_product(session, product_id)
    # The fetches below wait on other sites, up to MAX_PAGES_PER_RUN of
    # them. The rows they make are added, not flushed, so no connection is
    # taken again until the commit at the end.
    end_transaction(session)
    urls = [u.strip() for u in body.urls if u.strip()]
    if not urls:
        raise HTTPException(status_code=422, detail="At least one URL is required.")
    if len(urls) > MAX_PAGES_PER_RUN:
        raise HTTPException(
            status_code=422,
            detail=f"{len(urls)} URLs requested; at most {MAX_PAGES_PER_RUN} may be "
            "fetched in one call.",
        )

    results: list[FetchResultOut] = []
    total_characters = 0

    for url in urls:
        fetched = fetch_url_safely(url)
        if not fetched.ok or fetched.content is None:
            results.append(
                FetchResultOut(
                    url=url, final_url=fetched.final_url, ok=False, error=fetched.error
                )
            )
            continue

        text, title = extract_web_text(fetched.content, fetched.content_type)

        stripped_len = len(text.strip())
        if stripped_len < MIN_PAGE_CHARS:
            # Confirmed live (2026-09-17, the real datto-rmm test run): a
            # page that renders its real content via client-side JavaScript
            # extracts to 0 characters through this static parser, and an
            # AI call given that little input still confidently fabricated
            # control proposals. Refused here, before ever being stored,
            # matching document.py's own "a successful-looking extraction
            # that yields almost nothing is worse than a clean failure."
            results.append(
                FetchResultOut(
                    url=url, final_url=fetched.final_url, ok=False,
                    error=f"Extracted only {stripped_len} character(s) of text -- this "
                    "usually means the page renders its content via JavaScript, which "
                    "this fetcher cannot see. Not stored. Try the page's printable/"
                    "plain-text version if one exists.",
                )
            )
            continue

        if len(text) > MAX_PAGE_CHARS:
            results.append(
                FetchResultOut(
                    url=url, final_url=fetched.final_url, ok=False,
                    error=f"Extracted text ({len(text):,} characters) exceeds the "
                    f"{MAX_PAGE_CHARS:,}-character per-page limit -- not stored.",
                )
            )
            continue

        doc_id = uuid.uuid4()
        ext = ".html"
        storage_key = f"products/{product_id}/{doc_id}/{doc_id}{ext}"
        storage.upload_file(storage_key, fetched.content, "text/html")

        doc = ProductDocument(
            id=doc_id,
            product_id=product_id,
            title=title or url,
            kind="web_research",
            source_docs_ref=url,
            storage_key=storage_key,
            mime_type="text/html",
            file_size_bytes=len(fetched.content),
            sha256_hash=hashlib.sha256(fetched.content).hexdigest(),
        )
        session.add(doc)
        log_event(
            session,
            org_id=None,
            action="product_document.upload",
            entity_type="product_document",
            entity_id=doc.id,
            after_value={
                "product_id": str(product_id), "title": doc.title,
                "kind": "web_research", "url": url,
            },
            context={"via": "api", "feature": "ai_research"},
            actor=str(current_user.id),
            actor_type=actor_type_for(current_user),
        )
        total_characters += len(text)
        results.append(
            FetchResultOut(
                url=url, final_url=fetched.final_url, ok=True, title=title,
                characters=len(text), document_id=doc_id,
            )
        )

    session.commit()

    return FetchUrlsOut(
        results=results,
        pages_fetched=sum(1 for r in results if r.ok),
        total_characters=total_characters,
        estimated_added_tokens=total_characters // 4,
    )


@router.post(
    "/{product_id}/import/from-documents-with-research",
    response_model=GenerateJobOut,
    status_code=202,
)
def import_from_documents_with_research(
    product_id: uuid.UUID,
    files: list[UploadFile] = File(...),
    research_document_ids: str = Form(""),
    category: str = Form("ESP"),
    asset_type: str = Form("SPA"),
    framework: str = Form("NIST 800-171 Rev 2 / CMMC L2"),
    session: Session = Depends(get_session),
    storage: StorageClient = Depends(get_storage_client),
    current_user: CurrentUser = Depends(require_role("msp_admin", "consultant_admin")),
) -> GenerateJobOut:
    """Start a re-generate for an EXISTING product with already-fetched,
    already-approved documentation pages added, run by the worker
    (generate_jobs.py): one model call for the documents and one per page.

    §0, non-negotiable: web research may propose ADDITIONAL coverage; it
    may never override a CRM disclaim. Enforced in code by
    importers/research.py:merge_research(), which the job's result is built
    through, not by prompting either model call to behave.

    Writes nothing to the library -- the result is a dry-run preview, and
    /import/apply is still the only write path. The pages named by
    research_document_ids were already written as ProductDocument rows by
    /research/fetch, a deliberate act of its own.

    At least one CRM/baseline document is required -- "attached documents
    first, web as a supplement" (§0): web research supplements a
    document-based conclusion and cannot replace one. With no document there
    would be nothing for a web proposal to conflict with, silently defeating
    the check merge_research() exists to make.

    Everything that can be refused for free is refused here, before the
    job is queued: the files, the page ids, the combined page size, and a
    missing AI provider.
    """
    product = _get_product(session, product_id)
    if not (1 <= len(files) <= _MAX_INGEST_FILES):
        raise HTTPException(
            status_code=422,
            detail=f"Upload 1 to {_MAX_INGEST_FILES} documents (CRM and/or MSP baseline) -- "
            "web research supplements a document-based conclusion, it cannot replace one.",
        )

    doc_ids = [s.strip() for s in research_document_ids.split(",") if s.strip()]
    research_docs: list[ProductDocument] = []
    if doc_ids:
        try:
            parsed_ids = [uuid.UUID(s) for s in doc_ids]
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"Invalid document id: {exc}") from exc
        research_docs = session.scalars(
            select(ProductDocument).where(
                ProductDocument.id.in_(parsed_ids),
                ProductDocument.product_id == product_id,
                ProductDocument.kind == "web_research",
            )
        ).all()
        if len(research_docs) != len(parsed_ids):
            raise HTTPException(
                status_code=422,
                detail="One or more research_document_ids were not found for this product "
                "(or are not web_research documents).",
            )
        # Kept in the order given: the job's steps are the pages in this order.
        by_id = {d.id: d for d in research_docs}
        research_docs = [by_id[i] for i in parsed_ids]

    read = _read_ingest_files(files)

    total_web_chars = 0
    for doc in research_docs:
        text_, _title = extract_web_text(storage.get_bytes(doc.storage_key), doc.mime_type)
        total_web_chars += len(text_)
    if total_web_chars > MAX_TOTAL_WEB_CHARS:
        raise HTTPException(
            status_code=422,
            detail=f"Combined web-research text ({total_web_chars:,} characters) "
            f"exceeds the {MAX_TOTAL_WEB_CHARS:,}-character total limit for one "
            "ingestion run. Approve fewer pages.",
        )

    _require_ai_provider(session)
    return _start_generate(
        session,
        storage,
        current_user,
        kind="documents_with_research",
        product_key=product.key,
        product_id=product.id,
        params={
            "category": category,
            "asset_type": asset_type,
            "framework": framework,
            "research_document_ids": [str(d.id) for d in research_docs],
        },
        files=read,
        steps_total=1 + len(research_docs),
    )


# ---------------------------------------------------------------------------
# Publish / unpublish
# ---------------------------------------------------------------------------


@router.post("/{product_id}/publish", response_model=PublishOut)
def publish_product(
    product_id: uuid.UUID,
    session: Session = Depends(get_session),
    current_user: CurrentUser = Depends(require_role("msp_admin", "consultant_admin")),
) -> PublishOut:
    product = _get_product(session, product_id)
    was_published = product.is_published
    product.is_published = True
    log_event(
        session,
        org_id=None,
        action="product.publish",
        entity_type="product",
        entity_id=product.id,
        before_value={"is_published": was_published},
        after_value={"is_published": True},
        context={"via": "api"},
        actor=str(current_user.id),
        actor_type=actor_type_for(current_user),
    )
    session.commit()
    return PublishOut(id=product.id, is_published=True)


@router.post("/{product_id}/unpublish", response_model=PublishOut)
def unpublish_product(
    product_id: uuid.UUID,
    session: Session = Depends(get_session),
    current_user: CurrentUser = Depends(require_role("msp_admin", "consultant_admin")),
) -> PublishOut:
    product = _get_product(session, product_id)
    was_published = product.is_published
    product.is_published = False
    log_event(
        session,
        org_id=None,
        action="product.unpublish",
        entity_type="product",
        entity_id=product.id,
        before_value={"is_published": was_published},
        after_value={"is_published": False},
        context={"via": "api"},
        actor=str(current_user.id),
        actor_type=actor_type_for(current_user),
    )
    session.commit()
    return PublishOut(id=product.id, is_published=False)


# ---------------------------------------------------------------------------
# Documentation attachments
# ---------------------------------------------------------------------------


@router.get("/{product_id}/documents", response_model=list[ProductDocumentOut])
def list_documents(
    product_id: uuid.UUID, session: Session = Depends(get_session)
) -> list[ProductDocumentOut]:
    _get_product(session, product_id)
    docs = session.scalars(
        select(ProductDocument)
        .where(ProductDocument.product_id == product_id)
        .order_by(ProductDocument.uploaded_at)
    ).all()
    return [_document_out(d) for d in docs]


@router.post("/{product_id}/documents", response_model=ProductDocumentOut, status_code=201)
def upload_document(
    product_id: uuid.UUID,
    file: UploadFile = File(...),
    title: str | None = Form(None),
    kind: str = Form("other"),
    source_docs_ref: str | None = Form(None),
    session: Session = Depends(get_session),
    storage: StorageClient = Depends(get_storage_client),
    current_user: CurrentUser = Depends(require_role("msp_admin", "consultant_admin")),
) -> ProductDocumentOut:
    _get_product(session, product_id)
    if kind not in _VALID_DOCUMENT_KINDS:
        raise HTTPException(
            status_code=422,
            detail=f"kind must be one of: {sorted(_VALID_DOCUMENT_KINDS)}",
        )

    data = file.file.read()
    if len(data) > _MAX_FILE_BYTES:
        raise HTTPException(status_code=413, detail="File exceeds 50 MB limit")

    raw_name = _safe_filename(file.filename or "upload")
    ext = os.path.splitext(raw_name)[1].lower()
    if ext not in _ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=415,
            detail=f"File extension {ext!r} not permitted. Allowed: {sorted(_ALLOWED_EXTENSIONS)}",
        )

    mime = file.content_type or mimetypes.guess_type(raw_name)[0] or "application/octet-stream"
    if mime not in _ALLOWED_MIME_TYPES:
        raise HTTPException(
            status_code=415,
            detail=f"Content-Type {mime!r} not permitted. Allowed: {sorted(_ALLOWED_MIME_TYPES)}",
        )
    if not _verify_magic_bytes(data, mime):
        raise HTTPException(
            status_code=415, detail=f"File bytes do not match declared Content-Type {mime!r}"
        )

    display_title = title or raw_name
    doc_id = uuid.uuid4()
    # Deployment-wide (no org_id), unlike Evidence's per-org key -- Product
    # is deployment-wide data too. Store under UUID to prevent path
    # traversal; original name kept in title (matches Evidence's own
    # convention exactly).
    storage_key = f"products/{product_id}/{doc_id}/{doc_id}{ext}"
    storage.upload_file(storage_key, data, mime)

    doc = ProductDocument(
        id=doc_id,
        product_id=product_id,
        title=display_title,
        kind=kind,
        source_docs_ref=source_docs_ref,
        storage_key=storage_key,
        mime_type=mime,
        file_size_bytes=len(data),
        sha256_hash=hashlib.sha256(data).hexdigest(),
    )
    session.add(doc)
    log_event(
        session,
        org_id=None,
        action="product_document.upload",
        entity_type="product_document",
        entity_id=doc.id,
        after_value={"product_id": str(product_id), "title": display_title, "kind": kind},
        context={"via": "api"},
        actor=str(current_user.id),
        actor_type=actor_type_for(current_user),
    )
    session.commit()
    return _document_out(doc)


@router.get("/{product_id}/documents/{document_id}/download")
def download_document(
    product_id: uuid.UUID,
    document_id: uuid.UUID,
    session: Session = Depends(get_session),
    storage: StorageClient = Depends(get_storage_client),
) -> RedirectResponse:
    # Deliberately NOT moved to the streamed-download pattern
    # routers/evidence.py uses for Evidence rows (docs/roadmap.md's
    # evidence-download-hardening entry) -- ProductDocument is
    # deployment-wide vendor baseline documentation (msp_admin/
    # consultant_admin only), not customer CUI evidence, and a genuinely
    # different model/router. Flagged there as a follow-up for the same
    # bearer-URL property, not silently left inconsistent.
    doc = session.get(ProductDocument, document_id)
    if doc is None or doc.product_id != product_id:
        raise HTTPException(status_code=404, detail="Document not found")
    url = storage.presigned_url(
        doc.storage_key,
        download_filename=download_filename(doc.title, os.path.splitext(doc.storage_key)[1]),
    )
    if not url:
        raise HTTPException(status_code=404, detail="Storage not configured")
    return RedirectResponse(url=url, status_code=302)


@router.delete("/{product_id}/documents/{document_id}", status_code=204)
def delete_document(
    product_id: uuid.UUID,
    document_id: uuid.UUID,
    session: Session = Depends(get_session),
    storage: StorageClient = Depends(get_storage_client),
    current_user: CurrentUser = Depends(require_role("msp_admin", "consultant_admin")),
) -> None:
    doc = session.get(ProductDocument, document_id)
    if doc is None or doc.product_id != product_id:
        raise HTTPException(status_code=404, detail="Document not found")
    storage.delete_file(doc.storage_key)
    log_event(
        session,
        org_id=None,
        action="product_document.delete",
        entity_type="product_document",
        entity_id=doc.id,
        before_value={"product_id": str(product_id), "title": doc.title, "kind": doc.kind},
        context={"via": "api"},
        actor=str(current_user.id),
        actor_type=actor_type_for(current_user),
    )
    session.delete(doc)
    session.commit()
