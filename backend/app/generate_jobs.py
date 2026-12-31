"""The baseline generate as a job the worker runs (migration 0080).

A with-research generate takes longer than any request window: on live the
document call took 66 s (154 s on a larger CRM) and each page 34 s, so ten
pages need about 408 s (docs/roadmap.md, "The with-research generate timed
out at 60 s on live"). The request now stores the inputs, writes a
`baseline_generate_job` row and returns at once; the worker makes the model
calls and writes the result to the row; the wizard polls it. A generate
holds no request token and no connection while the model works.

**The five answers this was built to (Jarrod, 2026-12-02):**

- **While a job runs** the wizard shows the step (counted in model calls:
  "Reading the documents", then "Web page 3 of 6") and the time since it
  started, and offers Cancel. Cancel stops the job before its next call; a
  call already sent runs to its end.
- **The page can be left.** The job and its result are on the server.
  Library > Tools lists every open generate, and opening one shows it
  running or opens its result at the review step.
- **A backend restart** does nothing to a job, which does not run there.
  **A worker restart**, which every deploy is, ends the job in progress:
  it is recorded `failed` with the step it was on, either by the worker as
  it stops (`WorkerStopping`) or, if it was killed first, by the next
  worker to look (`reconcile_orphans`). Nothing retries it on its own,
  because a retry spends model calls; Retry is a person's button, and it
  resumes after the last call that finished (`partial`), so a call that
  succeeded is never paid for twice.
- **A second generate for the same tool** is refused while one is queued
  or running, naming who started it and when. The database holds that
  (`uq_baseline_generate_job_one_open_per_tool`), so two clicks at once
  cannot both get through. Once the first has finished, a new one is
  allowed and replaces it (`replaced`).
- **A failure** is shown on the wizard if it is open, on the open-generates
  list in Library > Tools, and in the row: the error, the step, who
  started it. Not a banner: it is not a fault in the hosting an operator
  fixes (CLAUDE.md, "Banners").

**How long things live.** The inputs are the vendor documents the person
uploaded, up to two of 50 MB. Stored, they go into the bucket and so into
every snapshot taken while they exist, so each has a stated end:

- **Inputs are deleted as soon as nothing can use them.**
  - On apply, a `documents` job's inputs become the tool's attached
    documents (as the wizard's browser upload made them before) and the
    job's copies are deleted. A `documents_with_research` job's are
    deleted when it succeeds: nothing reads them after.
  - On discard, cancel, or replacement by a newer generate: deleted.
  - On failure they are kept, for Retry, for `FAILED_KEEP` (3 days)
    after the failure. Retry exists for a transient fault noticed the
    same day: a rate limit, an overload, a deploy mid-run. Three days
    covers a failure on a Friday evening seen on Monday. Each day kept
    puts them in one more daily snapshot, under a 5 GiB cap for all 14
    (docs/deployment.md, "Local snapshots"). Then the job is `expired`.
- **A result nobody applies** is kept for `RESULT_KEEP` (7 days) after
  the generate finished: a working week to review it. Then the job is
  `expired`, and its result and any inputs are deleted. The result is the
  model's draft of a vendor mapping: no customer data, a few hundred KB.
- **The recommendation record** (recommendations.py, since 2026-12-29)
  is written when a generate succeeds and goes wherever its result goes:
  deleted on discard, replacement and expiry, kept when the generate is
  applied.
- **A job nobody picks up** (queued, no worker running) fails after
  `QUEUE_LIMIT` (1 hour), saying a worker may not be running. Its inputs
  then follow the failed rule.

So the longest a pair of inputs lives is 7 days, for a documents generate
finished and never applied, and it leaves the snapshot rotation 14 days
after that. `expire()` enforces all of this hourly, as the scheduled job
`baseline_generate_expire`; it also deletes the inputs of any closed job
whose earlier delete failed. Without a worker or `jobs-run-due`, neither
generates nor this sweep run.

**No org is set, and none should be.** Every table a generate reads is
deployment-wide: product, product_document, integration_connection, the
framework and its controls, the baseline's versions and rows, and the
footprint through `auth.product_deployment_footprint()`. A job runs in a
session with no org, as the admin route it replaced did. If a job body
ever reads an org-scoped table, it raises WR001 (migration 0077) and the
job fails saying so; `tests/test_generate_jobs.py` holds that, so a
future body that needs an org must set it rather than reading nothing.

**One job at a time per worker.** The worker runs a generate between its
scheduled-job ticks, so a long generate delays those by its length; every
scheduled job tolerates a late tick (scheduler.py, "Overlap policy").
"""

from __future__ import annotations

import logging
import os
import shutil
import signal
import socket
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import create_engine, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from . import recommendations
from .baseline import (
    BaselineEntry,
    BaselineSummary,
    Classification,
    ControlEntry,
    EvidenceSpec,
    ProductMeta,
)
from .config import get_settings
from .db import SessionLocal
from .models import BaselineGenerateJob, ProductDocument

logger = logging.getLogger(__name__)

KINDS = ("documents", "documents_with_research")
OPEN = ("queued", "running")
# A job a person may still act on: open, or finished and not closed.
LIVE = ("queued", "running", "succeeded", "failed")
CLOSED = ("cancelled", "applied", "discarded", "replaced", "expired")

QUEUE_LIMIT = timedelta(hours=1)
FAILED_KEEP = timedelta(days=3)
RESULT_KEEP = timedelta(days=7)

# Per model call, from live's measurements (connectors/ai.py says why).
#
# The document call's limit and its output cap are one pair, not two
# numbers (Jarrod, 2026-12-30):
#
#     limit >= cap / worst-case rate, with margin
#     32,768 tokens (importers/document.py, _INGEST_MAX_TOKENS)
#       / 45 tokens a second (DOCUMENT_CALL_WORST_RATE) = 729 s -> 750 s
#
# 45 is an assumption, set below every rate observed: 49, 58, 68 and 69
# output tokens a second (docs/roadmap.md, "T.2's backend"). The limit
# was 600 s, sized on 58, until a call ran at 49: at that rate an answer
# the cap permits (663 s) would have been stopped before it could
# finish, so the cap could not be reached. Change the cap and the limit
# moves with it. A call observed slower than 45 means revisit the pair.
# Test: test_the_document_calls_limit_lets_an_answer_reach_the_output_cap
# (tests/test_generate_jobs.py).
DOCUMENT_CALL_WORST_RATE = 45
DOCUMENT_CALL_TIMEOUT = 750.0
PAGE_CALL_TIMEOUT = 120.0

STEP_DOCUMENTS = "Reading the documents"

WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"


class GenerateInProgress(Exception):
    """A generate for this tool is already queued or running."""

    def __init__(self, job: BaselineGenerateJob):
        super().__init__(f"A generate for {job.product_key} is already {job.status}.")
        self.job = job


class WorkerStopping(BaseException):
    """Raised inside a running generate when the worker is told to stop.
    A BaseException, so no `except Exception` in the model path swallows it."""


class _Cancelled(Exception):
    pass


def page_step(n: int, total: int) -> str:
    return f"Web page {n} of {total}"


# ---------------------------------------------------------------------------
# Exact JSON round trip for what a model call returned. Not to_yaml_dict:
# that drops empty fields and its reader minimises customer_owns rows, so
# a resumed job would not see what the call returned.
# ---------------------------------------------------------------------------


def control_to_json(c: ControlEntry) -> dict[str, Any]:
    d = asdict(c)
    d["classification"] = c.classification.value
    return d


def control_from_json(d: dict[str, Any]) -> ControlEntry:
    d = dict(d)
    d["classification"] = Classification(d["classification"])
    d["evidence"] = [EvidenceSpec(**e) for e in d.get("evidence") or []]
    return ControlEntry(**d)


def entry_to_json(e: BaselineEntry) -> dict[str, Any]:
    return {
        "product": asdict(e.product),
        "controls": [control_to_json(c) for c in e.controls],
        "summary": asdict(e.summary) if e.summary else None,
    }


def entry_from_json(d: dict[str, Any]) -> BaselineEntry:
    return BaselineEntry(
        product=ProductMeta(**d["product"]),
        controls=[control_from_json(c) for c in d["controls"]],
        summary=BaselineSummary(**d["summary"]) if d.get("summary") else None,
    )


# ---------------------------------------------------------------------------
# Starting, and a person's actions on a job (called by the routes)
# ---------------------------------------------------------------------------


def open_job_for(session: Session, product_key: str) -> BaselineGenerateJob | None:
    return session.scalars(
        select(BaselineGenerateJob).where(
            BaselineGenerateJob.product_key == product_key,
            BaselineGenerateJob.status.in_(OPEN),
        )
    ).first()


def enqueue(
    session: Session,
    storage,
    *,
    kind: str,
    product_key: str,
    product_id: uuid.UUID | None,
    params: dict[str, Any],
    files: list[tuple[str, str, bytes]],
    steps_total: int,
    started_by: uuid.UUID | None,
) -> tuple[BaselineGenerateJob, list[BaselineGenerateJob]]:
    """Write the job and store its inputs. Raises GenerateInProgress when
    one is already open for the key. Returns the job and the earlier
    finished jobs for the key it replaced; the caller commits, audits, and
    then calls delete_inputs on each replaced job."""
    if kind not in KINDS:
        raise ValueError(f"unknown generate kind {kind!r}")
    job_id = uuid.uuid4()
    inputs = [
        {
            "name": name,
            "mime": mime,
            "key": f"generate-jobs/{job_id}/{i}-{name}",
            "bytes": len(data),
        }
        for i, (name, mime, data) in enumerate(files)
    ]
    job = BaselineGenerateJob(
        id=job_id,
        kind=kind,
        product_key=product_key,
        product_id=product_id,
        status="queued",
        params=params,
        inputs=inputs,
        steps_total=steps_total,
        steps_done=0,
        attempts=[],
        started_by=started_by,
    )
    session.add(job)
    try:
        session.flush()
    except IntegrityError:
        session.rollback()
        existing = open_job_for(session, product_key)
        if existing is None:  # it finished between the insert and this read
            raise
        raise GenerateInProgress(existing) from None

    stored: list[str] = []
    try:
        for spec, (_name, mime, data) in zip(inputs, files, strict=True):
            storage.upload_file(spec["key"], data, mime)
            stored.append(spec["key"])
    except Exception:
        session.rollback()
        for key in stored:
            _delete_quietly(storage, key)
        raise

    replaced = list(
        session.scalars(
            select(BaselineGenerateJob).where(
                BaselineGenerateJob.product_key == product_key,
                BaselineGenerateJob.id != job_id,
                BaselineGenerateJob.status.in_(("succeeded", "failed")),
            )
        )
    )
    now = datetime.now(UTC)
    for old in replaced:
        old.status = "replaced"
        old.closed_at = now
        old.result = None
        old.partial = None
    recommendations.delete_for_jobs(session, [old.id for old in replaced])
    return job, replaced


def _delete_quietly(storage, key: str) -> bool:
    try:
        storage.delete_file(key)
        return True
    except Exception as exc:  # noqa: BLE001 -- the sweep tries again
        logger.warning("Could not delete generate input %s: %s", key, exc)
        return False


def delete_inputs(session: Session, storage, job: BaselineGenerateJob) -> None:
    """Delete the job's stored inputs and say so on the row. A key that
    fails to delete stays listed, so `expire()` tries it again."""
    remaining = [spec for spec in job.inputs or [] if not _delete_quietly(storage, spec["key"])]
    job.inputs = remaining
    if not remaining:
        job.inputs_deleted_at = datetime.now(UTC)


def cancel(session: Session, storage, job: BaselineGenerateJob) -> None:
    """Queued: cancelled at once. Running: the worker stops before its
    next call. Inputs go when the job is cancelled."""
    if job.status == "queued":
        job.status = "cancelled"
        job.finished_at = job.closed_at = datetime.now(UTC)
        job.partial = None
        job.step_label = None
    elif job.status == "running":
        job.cancel_requested_at = datetime.now(UTC)
    else:
        raise ValueError(f"A {job.status} generate cannot be cancelled.")


def discard(session: Session, job: BaselineGenerateJob) -> None:
    if job.status not in ("succeeded", "failed"):
        raise ValueError(f"A {job.status} generate cannot be discarded.")
    job.status = "discarded"
    job.closed_at = datetime.now(UTC)
    job.result = None
    job.partial = None
    recommendations.delete_for_jobs(session, [job.id])


def retryable(job: BaselineGenerateJob) -> bool:
    return job.status == "failed" and bool(job.inputs) and job.inputs_deleted_at is None


def retry(session: Session, job: BaselineGenerateJob) -> None:
    """Back to the queue, keeping `partial`, so the run resumes after the
    last model call that finished. Raises GenerateInProgress when another
    generate for the tool has started since."""
    if not retryable(job):
        raise ValueError(
            "This generate cannot be retried: it has not failed, or its inputs are gone."
        )
    job.attempts = [
        *(job.attempts or []),
        {
            "started_at": job.started_at.isoformat() if job.started_at else None,
            "finished_at": job.finished_at.isoformat() if job.finished_at else None,
            "error": job.error,
            "failed_step": job.failed_step,
        },
    ]
    job.status = "queued"
    job.queued_at = datetime.now(UTC)
    job.started_at = job.finished_at = None
    job.error = job.failed_step = None
    job.cancel_requested_at = None
    job.worker_id = None
    try:
        session.flush()
    except IntegrityError:
        session.rollback()
        existing = open_job_for(session, job.product_key)
        if existing is None:
            raise
        raise GenerateInProgress(existing) from None


def take_inputs_for_apply(
    session: Session, storage, job: BaselineGenerateJob, product_id: uuid.UUID
) -> list[ProductDocument]:
    """Close a succeeded job on apply. A `documents` job's inputs become the
    tool's attached documents, as the wizard's own upload made them before
    this slice (kind "other", titled by file name). Returns the documents
    made, for the caller to audit; the caller then deletes the job's copies
    with delete_inputs after committing."""
    if job.status != "succeeded":
        raise ValueError(f"A {job.status} generate cannot be applied.")
    docs: list[ProductDocument] = []
    if job.kind == "documents":
        import hashlib

        for spec in job.inputs or []:
            data = storage.get_bytes(spec["key"])
            doc_id = uuid.uuid4()
            ext = os.path.splitext(spec["name"])[1].lower()
            key = f"products/{product_id}/{doc_id}/{doc_id}{ext}"
            storage.upload_file(key, data, spec["mime"])
            doc = ProductDocument(
                id=doc_id,
                product_id=product_id,
                title=spec["name"],
                kind="other",
                storage_key=key,
                mime_type=spec["mime"],
                file_size_bytes=len(data),
                sha256_hash=hashlib.sha256(data).hexdigest(),
            )
            session.add(doc)
            docs.append(doc)
    job.status = "applied"
    job.product_id = product_id
    job.closed_at = datetime.now(UTC)
    job.result = None
    job.partial = None
    recommendations.mark_applied(session, job.id, product_id)
    return docs


def expires_at(job: BaselineGenerateJob) -> datetime | None:
    """When expire() will close this job, or None if it will not."""
    if job.status == "queued":
        return job.queued_at + QUEUE_LIMIT
    if job.status == "failed" and job.finished_at:
        return job.finished_at + FAILED_KEEP
    if job.status == "succeeded" and job.finished_at:
        return job.finished_at + RESULT_KEEP
    return None


# ---------------------------------------------------------------------------
# The worker side
# ---------------------------------------------------------------------------


def _lock_key(job_id: uuid.UUID) -> int:
    from .scheduler import _lock_key as scheduler_lock_key

    return scheduler_lock_key(f"baseline_generate_job:{job_id}")


def _lock_engine():
    """A NullPool engine of its own: the advisory lock lives exactly as long
    as the connection, which a killed worker's does not (scheduler.py,
    "No double-runs")."""
    return create_engine(get_settings().database_url, poolclass=NullPool, future=True)


def _update(job_id: uuid.UUID, **values) -> None:
    """A short transaction of its own, so no connection is held while a
    model call runs."""
    session = SessionLocal()
    try:
        session.execute(
            update(BaselineGenerateJob).where(BaselineGenerateJob.id == job_id).values(**values)
        )
        session.commit()
    finally:
        session.close()


def reconcile_orphans() -> list[uuid.UUID]:
    """A job marked running whose lock nobody holds was being run by a
    worker that died before it could record anything (SIGKILL, a host
    reboot). Record it failed, naming the step."""
    session = SessionLocal()
    try:
        running = list(
            session.scalars(
                select(BaselineGenerateJob).where(BaselineGenerateJob.status == "running")
            )
        )
    finally:
        session.close()
    orphans: list[uuid.UUID] = []
    if not running:
        return orphans
    engine = _lock_engine()
    try:
        with engine.connect() as conn:
            for job in running:
                key = _lock_key(job.id)
                if not conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": key}).scalar():
                    continue
                try:
                    _update(
                        job.id,
                        status="failed",
                        finished_at=datetime.now(UTC),
                        failed_step=job.step_label,
                        error=(
                            f"The worker stopped during \"{job.step_label or 'the start'}\" and "
                            "could not record it: it was killed or the host restarted. Retry "
                            "resumes after the last model call that finished."
                        ),
                    )
                    orphans.append(job.id)
                finally:
                    conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": key})
    finally:
        engine.dispose()
    return orphans


def run_next(storage=None, *, provider_factory: Callable | None = None) -> dict | None:
    """Run the oldest queued generate, if any, to its end. Never raises for
    a job's own failure: that is recorded on the row. Returns an outcome
    dict, or None when nothing was queued. WorkerStopping propagates after
    the job is recorded, so the worker can exit."""
    from .storage import get_storage_client

    reconcile_orphans()
    storage = storage or get_storage_client()

    engine = _lock_engine()
    lock_conn = engine.connect()
    key = None
    try:
        session = SessionLocal()
        try:
            row = session.execute(
                select(BaselineGenerateJob.id)
                .where(BaselineGenerateJob.status == "queued")
                .order_by(BaselineGenerateJob.queued_at)
                .limit(1)
                .with_for_update(skip_locked=True)
            ).first()
            if row is None:
                session.rollback()
                return None
            job_id = row[0]
            key = _lock_key(job_id)
            got = lock_conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": key}).scalar()
            if not got:
                session.rollback()
                key = None
                return None
            session.execute(
                update(BaselineGenerateJob)
                .where(BaselineGenerateJob.id == job_id)
                .values(
                    status="running",
                    started_at=datetime.now(UTC),
                    worker_id=WORKER_ID,
                    step_label=None,
                )
            )
            session.commit()
        finally:
            session.close()

        return _run(job_id, storage, provider_factory)
    finally:
        try:
            if key is not None:
                lock_conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": key})
        finally:
            lock_conn.close()
            engine.dispose()


def _check_cancel(job_id: uuid.UUID) -> None:
    session = SessionLocal()
    try:
        requested = session.scalar(
            select(BaselineGenerateJob.cancel_requested_at).where(BaselineGenerateJob.id == job_id)
        )
    finally:
        session.close()
    if requested is not None:
        raise _Cancelled()


def _run(job_id: uuid.UUID, storage, provider_factory) -> dict:
    from .ai import get_ai_provider

    session = SessionLocal()
    tmp_dir = tempfile.mkdtemp(prefix="wingrc-generate-")
    step = None
    started = time.monotonic()
    try:
        job = session.get(BaselineGenerateJob, job_id)
        params = dict(job.params)
        partial = dict(job.partial or {})
        kind = job.kind
        product_key = job.product_key

        import hashlib

        started_by = job.started_by
        product_id = job.product_id
        paths: list[str] = []
        hashes: dict[str, str] = {}
        for spec in job.inputs or []:
            data = storage.get_bytes(spec["key"])
            if not data:
                raise RuntimeError(
                    f"The stored input {spec['name']!r} is missing, so this generate "
                    "cannot run. Start a new one with the documents."
                )
            path = os.path.join(tmp_dir, spec["name"])
            with open(path, "wb") as fh:
                fh.write(data)
            paths.append(path)
            hashes[spec["name"]] = hashlib.sha256(data).hexdigest()

        pages: list[tuple[str, str, str]] = []  # (document id, url, text)
        if kind == "documents_with_research":
            from .web_fetch import extract_web_text

            ids = [uuid.UUID(s) for s in params.get("research_document_ids") or []]
            docs = {
                d.id: d
                for d in session.scalars(select(ProductDocument).where(ProductDocument.id.in_(ids)))
            }
            for doc_id in ids:
                doc = docs.get(doc_id)
                if doc is None:
                    raise RuntimeError(
                        f"Research page {doc_id} was removed from the tool after this "
                        "generate was started."
                    )
                body, _title = extract_web_text(storage.get_bytes(doc.storage_key), doc.mime_type)
                pages.append((str(doc_id), doc.source_docs_ref or doc.title, body))

        ai_provider = (provider_factory or get_ai_provider)(session)
        session.commit()  # nothing is held while the model works

        from .importers.document import ingest_document_with_recommendations
        from .importers.research import ingest_web_page

        if "primary" not in partial:
            _check_cancel(job_id)
            step = STEP_DOCUMENTS
            _update(job_id, step_label=step)
            ingested = ingest_document_with_recommendations(
                *paths,
                product_key=product_key,
                ai_provider=ai_provider,
                category=params.get("category", "ESP"),
                asset_type=params.get("asset_type", "SPA"),
                framework=params.get("framework", "NIST 800-171 Rev 2 / CMMC L2"),
                timeout=DOCUMENT_CALL_TIMEOUT,
            )
            partial["primary"] = entry_to_json(ingested.entry)
            # Checked now, while the documents' text is in hand, and kept
            # with the call's answer so a resumed job does not check again.
            partial["recommendation"] = recommendations.check(
                ingested.recommendations, ingested.sources, hashes
            )
            _update(job_id, partial=partial, steps_done=1)

        # Keyed by the research document's id: what one page call returned.
        done_pages: dict[str, list] = partial.setdefault("pages", {})
        for n, (doc_key, url, body) in enumerate(pages, start=1):
            if doc_key in done_pages:
                continue
            _check_cancel(job_id)
            step = page_step(n, len(pages))
            _update(job_id, step_label=step)
            entries = ingest_web_page(
                body, source_url=url, ai_provider=ai_provider, timeout=PAGE_CALL_TIMEOUT
            )
            done_pages[doc_key] = [control_to_json(c) for c in entries]
            _update(job_id, partial=partial, steps_done=1 + len(done_pages))

        step = "Checking the result"
        _update(job_id, step_label=step)
        # A job whose document call finished before 2026-12-29 has no
        # checked recommendation, and gets no record.
        checked = partial.get("recommendation")
        result, recommended_rows = _assemble(
            session,
            primary=entry_from_json(partial["primary"]),
            web_entries=[control_from_json(c) for k, _u, _b in pages for c in done_pages[k]],
            research_urls=[url for _k, url, _b in pages],
            research_chars=sum(len(b) for _k, _u, b in pages),
            identity=ai_provider.identity,
            elapsed=time.monotonic() - started,
            with_research=bool(pages),
            checked=checked,
        )
        # The assembly only read; end its transaction before the result is
        # recorded, so nothing this session holds outlives the write.
        session.commit()
        _succeed(
            job_id,
            result,
            None
            if checked is None
            else {
                "product_key": product_key,
                "product_id": product_id,
                "route": kind,
                "model": ai_provider.identity,
                "run_by": started_by,
                "sources": checked["sources"],
                "rows": recommended_rows,
            },
        )
        if kind == "documents_with_research":
            _close_inputs(job_id, storage)
        return {"job": str(job_id), "outcome": "succeeded"}
    except _Cancelled:
        session.rollback()
        _update(
            job_id,
            status="cancelled",
            finished_at=datetime.now(UTC),
            closed_at=datetime.now(UTC),
            partial=None,
            step_label=None,
        )
        _close_inputs(job_id, storage)
        return {"job": str(job_id), "outcome": "cancelled"}
    except WorkerStopping:
        session.rollback()
        _record_failure(
            job_id,
            step,
            f"The worker was stopped during \"{step or 'the start'}\" (a deploy or a "
            "restart stops it). Retry resumes after the last model call that finished.",
        )
        raise
    except Exception as exc:  # noqa: BLE001 -- recorded on the row, never re-raised
        session.rollback()
        _record_failure(job_id, step, str(exc) or exc.__class__.__name__)
        logger.warning("Generate %s failed at %s: %s", job_id, step, exc)
        return {"job": str(job_id), "outcome": "failed", "error": str(exc)}
    finally:
        session.close()
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _succeed(job_id: uuid.UUID, result: dict, recommendation: dict | None) -> None:
    """The result and its recommendation record, in one transaction: a
    succeeded generate has both or, for a job from before the record
    existed, neither."""
    session = SessionLocal()
    try:
        if recommendation is not None:
            recommendations.record(session, job_id=job_id, **recommendation)
            session.flush()
        session.execute(
            update(BaselineGenerateJob)
            .where(BaselineGenerateJob.id == job_id)
            .values(
                status="succeeded",
                result=result,
                finished_at=datetime.now(UTC),
                step_label=None,
                error=None,
                failed_step=None,
            )
        )
        session.commit()
    finally:
        session.close()


def _record_failure(job_id: uuid.UUID, step: str | None, error: str) -> None:
    _update(
        job_id,
        status="failed",
        finished_at=datetime.now(UTC),
        failed_step=step,
        error=error,
    )


def _close_inputs(job_id: uuid.UUID, storage) -> None:
    session = SessionLocal()
    try:
        job = session.get(BaselineGenerateJob, job_id)
        delete_inputs(session, storage, job)
        session.commit()
    finally:
        session.close()


def _assemble(
    session: Session,
    *,
    primary: BaselineEntry,
    web_entries: list[ControlEntry],
    research_urls: list[str],
    research_chars: int,
    identity: str,
    elapsed: float,
    with_research: bool,
    checked: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The preview a person reviews: what the routes returned before this
    slice, built the same way (routers/admin_products.py's helpers). And
    the recommendation's rows with their held-back reasons, which need the
    preview (recommendations.py). Reads only."""
    from .baseline import to_yaml_dict
    from .baseline_import import build_preview
    from .importers.research import merge_research
    from .routers import admin_products as ap

    if with_research:
        data_dict, extra_flags, summary = merge_research(primary, web_entries)
        source_docs = list(data_dict.get("product", {}).get("source_docs") or [])
        for url in research_urls:
            if url and url not in source_docs:
                source_docs.append(url)
        data_dict.setdefault("product", {})["source_docs"] = source_docs
    else:
        data_dict, extra_flags, summary = to_yaml_dict(primary), [], None

    data_dict.setdefault("product", {})["ai_generated_at"] = datetime.now(UTC).isoformat()
    data_dict["product"]["ai_generated_model"] = identity

    fw, ctrl_lookup = ap._load_framework_and_controls(session)
    if fw is None:
        raise RuntimeError("The framework is not seeded -- run 'wingrc seed-catalog' first.")
    preview = build_preview(session, data_dict, ctrl_lookup)
    preview.disclaim_flags = preview.disclaim_flags + extra_flags
    research = (
        ap.ResearchCostOut(
            pages_included=len(research_urls),
            total_web_characters=research_chars,
            estimated_added_tokens=research_chars // 4,
            ai_calls_added=len(research_urls),
            elapsed_seconds=round(elapsed, 1),
            controls_added_from_web=summary.controls_added_from_web if summary else 0,
            conflicts_flagged=summary.conflicts_flagged if summary else 0,
        )
        if with_research
        else None
    )
    import yaml as _yaml

    out = ap.DocumentIngestOut(
        yaml=_yaml.safe_dump(data_dict, sort_keys=False),
        preview=ap._preview_out(preview),
        product=ap._product_meta_out(data_dict.get("product") or {}),
        controls=ap._control_rows_out(preview.control_rows),
        research=research,
    )
    research_said: dict[str, list[str]] = {}
    for web in web_entries:
        ids = web.control if isinstance(web.control, list) else [web.control]
        for cid in ids:
            research_said.setdefault(cid, []).append(web.classification.value)
    recommended_rows = recommendations.build_rows(
        controls=data_dict.get("controls") or [],
        checked=checked,
        existing=recommendations.existing_values(session, preview.product_key),
        research=research_said,
        conflict_rows={f.row_index for f in extra_flags},
        problem_rows=recommendations.h8_rows(preview.row_problems),
    )
    return out.model_dump(mode="json"), recommended_rows


# ---------------------------------------------------------------------------
# The hourly sweep (scheduler.py's baseline_generate_expire)
# ---------------------------------------------------------------------------


def expire(session: Session, storage=None, *, now: datetime | None = None) -> dict:
    """Apply the lifetimes in this module's docstring. Returns counts."""
    from .storage import get_storage_client

    storage = storage or get_storage_client()
    now = now or datetime.now(UTC)
    counts = {"queue_timeouts": 0, "failed_expired": 0, "results_expired": 0, "inputs_deleted": 0}

    for job in session.scalars(
        select(BaselineGenerateJob).where(
            BaselineGenerateJob.status == "queued",
            BaselineGenerateJob.queued_at < now - QUEUE_LIMIT,
        )
    ):
        job.status = "failed"
        job.finished_at = now
        job.failed_step = None
        job.error = (
            "No worker picked this generate up within an hour of it being queued. The "
            "worker may not be running (docs/deployment.md, the worker service)."
        )
        counts["queue_timeouts"] += 1

    for status, keep, key in (
        ("failed", FAILED_KEEP, "failed_expired"),
        ("succeeded", RESULT_KEEP, "results_expired"),
    ):
        for job in session.scalars(
            select(BaselineGenerateJob).where(
                BaselineGenerateJob.status == status,
                BaselineGenerateJob.finished_at < now - keep,
            )
        ):
            job.status = "expired"
            job.closed_at = now
            job.result = None
            job.partial = None
            recommendations.delete_for_jobs(session, [job.id])
            counts[key] += 1
    session.commit()

    for job in session.scalars(
        select(BaselineGenerateJob).where(BaselineGenerateJob.status.in_(CLOSED))
    ):
        if job.inputs:
            delete_inputs(session, storage, job)
            counts["inputs_deleted"] += 1
    session.commit()
    return counts


# ---------------------------------------------------------------------------
# For the worker loop
# ---------------------------------------------------------------------------


class StopOnSignal:
    """Installed by `wingrc worker`: SIGTERM/SIGINT set `stopping`, and while
    a generate is running, also raise WorkerStopping inside it, so the job
    is recorded as stopped by a deploy rather than left for the orphan
    check. Outside a generate a signal only sets the flag."""

    def __init__(self) -> None:
        self.stopping = False
        self.in_generate = False

    def install(self) -> None:
        signal.signal(signal.SIGTERM, self._handle)
        signal.signal(signal.SIGINT, self._handle)

    def _handle(self, signum, frame) -> None:
        self.stopping = True
        if self.in_generate:
            self.in_generate = False
            raise WorkerStopping()

    def run_generate(self, storage=None) -> dict | None:
        self.in_generate = True
        try:
            return run_next(storage)
        finally:
            self.in_generate = False


def open_jobs_summary(session: Session) -> list[dict]:
    """Queued and running generates, for deploy.sh's warning."""
    return [
        {
            "id": str(j.id),
            "product_key": j.product_key,
            "status": j.status,
            "step": j.step_label,
            "steps_done": j.steps_done,
            "steps_total": j.steps_total,
        }
        for j in session.scalars(
            select(BaselineGenerateJob)
            .where(BaselineGenerateJob.status.in_(OPEN))
            .order_by(BaselineGenerateJob.queued_at)
        )
    ]
