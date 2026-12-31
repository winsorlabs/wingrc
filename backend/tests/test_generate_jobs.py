"""The baseline generate as a job the worker runs (app/generate_jobs.py).

Each answer the job was built to (that module's docstring) has a test here:
the step it is on, leaving and coming back (the job and its result are on
the server), a worker that stops or dies mid-run, a second generate for the
same tool, how a failure is recorded, and how long the stored inputs and
an unapplied result live. The worker runs in-process, on the test's
connection, as wingrc_app with no org set (tests/generate_job_support.py).
"""
from __future__ import annotations

import signal
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app import generate_jobs
from app.ai.base import AIProvider
from app.auth import get_current_user
from app.baseline import (
    BaselineEntry,
    BaselineSummary,
    Classification,
    ControlEntry,
    EvidenceSpec,
    ProductMeta,
)
from app.db import get_session
from app.main import app
from app.models import (
    AuditLog,
    BaselineGenerateJob,
    Contact,
    Organization,
    Product,
    ProductDocument,
)
from tests.conftest import _app_session, _authed
from tests.generate_job_support import SharedStorage, as_the_worker, run_worker, use_shared_storage
from tests.test_admin_products import (
    _STUB_EXTRACTED_TEXT,
    _fake_pdf_bytes,
    _seed_framework_and_control,
    _stub_ingest_response,
)

# ---------------------------------------------------------------------------
# No database
# ---------------------------------------------------------------------------


def test_the_lifetimes_and_timeouts_are_written_out():
    """Written out, not read from the module: the numbers Jarrod was told."""
    assert generate_jobs.QUEUE_LIMIT == timedelta(hours=1)
    assert generate_jobs.FAILED_KEEP == timedelta(days=3)
    assert generate_jobs.RESULT_KEEP == timedelta(days=7)
    assert generate_jobs.DOCUMENT_CALL_TIMEOUT == 750
    assert generate_jobs.PAGE_CALL_TIMEOUT == 120


def test_the_document_calls_limit_lets_an_answer_reach_the_output_cap():
    """The cap and the limit are one pair (generate_jobs.py's comment): an
    answer the cap permits must be able to finish inside the limit at the
    assumed worst rate. At 600 s and 49 tokens a second it could not. The
    numbers are written out, so moving one alone fails here."""
    from app.importers.document import _INGEST_MAX_TOKENS

    assert _INGEST_MAX_TOKENS == 32768
    assert generate_jobs.DOCUMENT_CALL_WORST_RATE == 45
    assert generate_jobs.DOCUMENT_CALL_WORST_RATE < 49, "below the slowest rate observed"
    needed = _INGEST_MAX_TOKENS / generate_jobs.DOCUMENT_CALL_WORST_RATE
    assert 729 > needed > 728
    assert generate_jobs.DOCUMENT_CALL_TIMEOUT >= needed


def test_what_a_model_call_returned_survives_the_round_trip_exactly():
    """A resumed job must see what the call returned. to_yaml_dict would not
    do: its reader drops a customer_owns row's fields and its source."""
    entry = BaselineEntry(
        product=ProductMeta(
            key="k", name="N", provider="P", category="ESP", asset_type="SPA",
            framework="F", role="r", assumed_config=["a"], source_docs=["d.pdf"],
        ),
        controls=[
            ControlEntry(
                control=["IA.L2-3.5.1", "IA.L2-3.5.2"],
                classification=Classification.CUSTOMER_OWNS,
                objectives=["a"],
                provider_contribution="kept anyway",
                source="https://docs.example.com/x",
            ),
            ControlEntry(
                control="AU.L2-3.3.1",
                classification=Classification.PROVIDER_SATISFIES,
                evidence=[EvidenceSpec(artifact="Export", type="export", kb="KB1")],
                coverage_basis=None,
            ),
        ],
        summary=BaselineSummary(provider_satisfies=["AU.L2-3.3.1"], note="n"),
    )
    assert generate_jobs.entry_from_json(generate_jobs.entry_to_json(entry)) == entry


def _job(**kw):
    now = datetime(2026, 12, 2, 12, tzinfo=UTC)
    base = {"status": "queued", "queued_at": now, "finished_at": None}
    return SimpleNamespace(**{**base, **kw}), now


def test_expires_at_follows_the_lifetimes():
    job, now = _job()
    assert generate_jobs.expires_at(job) == now + timedelta(hours=1)
    job, now = _job(status="failed", finished_at=datetime(2026, 12, 2, 12, tzinfo=UTC))
    assert generate_jobs.expires_at(job) == now + timedelta(days=3)
    job, now = _job(status="succeeded", finished_at=datetime(2026, 12, 2, 12, tzinfo=UTC))
    assert generate_jobs.expires_at(job) == now + timedelta(days=7)
    for closed in ("applied", "discarded", "replaced", "expired", "cancelled", "running"):
        assert generate_jobs.expires_at(_job(status=closed)[0]) is None


def test_a_signal_stops_a_running_generate_and_only_sets_the_flag_otherwise():
    stopper = generate_jobs.StopOnSignal()
    stopper._handle(signal.SIGTERM, None)
    assert stopper.stopping

    stopper = generate_jobs.StopOnSignal()
    stopper.in_generate = True
    with pytest.raises(generate_jobs.WorkerStopping):
        stopper._handle(signal.SIGTERM, None)
    assert stopper.stopping


# ---------------------------------------------------------------------------
# With a database
# ---------------------------------------------------------------------------

class _Calls(AIProvider):
    """Answers each model call from `answers` in turn (a str, or an
    exception to raise), recording each call's timeout."""

    def __init__(self, answers, on_call=None):
        self.answers = list(answers)
        self.timeouts: list[float | None] = []
        self.on_call = on_call

    def complete(self, system, user, *, max_tokens=8192, timeout=None):
        self.timeouts.append(timeout)
        if self.on_call:
            self.on_call(len(self.timeouts))
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    @property
    def identity(self) -> str:
        return "anthropic:stub-model"


@pytest.fixture
def storage():
    return SharedStorage()


@pytest.fixture
def admin_client(db_session, fake_msp_admin, storage):
    app.dependency_overrides[get_session] = _app_session(db_session)
    app.dependency_overrides[get_current_user] = _authed(db_session, fake_msp_admin)
    use_shared_storage(storage)
    yield TestClient(app)
    app.dependency_overrides.clear()


def _start(client, key="gen-tool", name="crm.pdf"):
    return client.post(
        "/admin/products/import/from-documents",
        files={"files": (name, _fake_pdf_bytes(), "application/pdf")},
        data={"product_key": key},
    )


def _web_page(db_session, storage, product, url, body="Page text " * 40):
    doc = ProductDocument(
        product_id=product.id, title=url, kind="web_research", source_docs_ref=url,
        storage_key=f"products/{product.id}/{uuid.uuid4()}.html", mime_type="text/html",
        file_size_bytes=10, sha256_hash="0" * 64,
    )
    db_session.add(doc)
    db_session.flush()
    storage.upload_file(doc.storage_key, f"<html><body>{body}</body></html>".encode(), "text/html")
    return doc


def _existing_product(admin_client, db_session, seed, key="gen-existing"):
    from tests.test_admin_products import _valid_yaml

    r = admin_client.post(
        "/admin/products/import/apply",
        files={"file": ("p.yaml", _valid_yaml(key, seed["ctrl"].control_id), "application/x-yaml")},
    )
    assert r.status_code == 201, "fixture must apply a product, or these tests prove nothing"
    return db_session.scalars(select(Product).where(Product.key == key)).one()


def _web_answer(control_id="AU.L2-3.3.1"):
    import json

    return json.dumps({"controls": [{
        "control": control_id, "classification": "provider_satisfies",
        "objectives": ["a"], "provider_contribution": "Logs it.",
        "customer_action": "Review.", "evidence": [{"artifact": "Log export", "type": "export"}],
    }]})


def _start_research(admin_client, product, docs):
    return admin_client.post(
        f"/admin/products/{product.id}/import/from-documents-with-research",
        files={"files": ("crm.pdf", _fake_pdf_bytes(), "application/pdf")},
        data={"research_document_ids": ",".join(str(d.id) for d in docs)},
    )


def _get(client, job_id):
    return client.get(f"/admin/products/generate-jobs/{job_id}").json()


def _patches(provider):
    return (
        patch("app.routers.admin_products.get_ai_provider", return_value=provider),
        patch("app.importers.document.extract_text", return_value=_STUB_EXTRACTED_TEXT),
    )


@pytest.mark.integration
def test_starting_returns_the_queued_job_at_once_and_stores_the_inputs(
    admin_client, db_session, storage
):
    seed = _seed_framework_and_control(db_session)
    provider = _Calls([_stub_ingest_response(seed["ctrl"].control_id)])
    p1, p2 = _patches(provider)
    with p1, p2:
        r = _start(admin_client)
    assert r.status_code == 202, r.text
    job = r.json()
    assert job["status"] == "queued"
    assert job["steps_total"] == 1 and job["steps_done"] == 0
    assert job["input_names"] == ["crm.pdf"] and job["inputs_kept"]
    assert provider.timeouts == [], "the route must make no model call"
    assert [k for k in storage.files if k.startswith(f"generate-jobs/{job['id']}/")]
    audit = db_session.scalars(
        select(AuditLog).where(AuditLog.entity_id == uuid.UUID(job["id"]))
    ).all()
    assert [a.action for a in audit] == ["baseline_generate.start"]


@pytest.mark.integration
def test_the_worker_runs_it_to_a_result_the_screen_reads_back(admin_client, db_session, storage):
    seed = _seed_framework_and_control(db_session)
    provider = _Calls([_stub_ingest_response(seed["ctrl"].control_id)])
    p1, p2 = _patches(provider)
    with p1, p2:
        job_id = _start(admin_client).json()["id"]
        outcomes = run_worker(db_session, storage)
    assert outcomes == [{"job": job_id, "outcome": "succeeded"}]
    job = _get(admin_client, job_id)
    assert job["status"] == "succeeded", job["error"]
    assert job["steps_done"] == 1 and job["step_label"] is None
    assert "gen-tool" in job["result"]["yaml"]
    assert job["result"]["product"]["ai_generated_model"] == "anthropic:stub-model"
    assert provider.timeouts == [generate_jobs.DOCUMENT_CALL_TIMEOUT]
    # A documents generate keeps its inputs until apply, which attaches them.
    assert job["inputs_kept"]
    assert job["expires_at"] is not None
    listed = admin_client.get("/admin/products/generate-jobs").json()
    assert [j["id"] for j in listed] == [job_id]
    assert listed[0]["result"] is None, "the list carries no results"


@pytest.mark.integration
def test_a_second_generate_for_the_same_tool_is_refused_naming_the_first(
    admin_client, db_session, fake_msp_admin
):
    seed = _seed_framework_and_control(db_session)
    p1, p2 = _patches(_Calls([_stub_ingest_response(seed["ctrl"].control_id)]))
    with p1, p2:
        first = _start(admin_client).json()
        r = _start(admin_client, name="other.pdf")
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["job_id"] == first["id"]
    assert "already queued" in detail["message"]
    assert "Library > Tools" in detail["message"]


@pytest.mark.integration
def test_the_database_holds_one_open_generate_per_tool(db_session):
    """Not the route's check: two inserts at once must not both get in."""
    nested = db_session.begin_nested()
    for _ in range(2):
        db_session.add(BaselineGenerateJob(
            kind="documents", product_key="race-tool", status="queued",
            params={}, inputs=[], steps_total=1, steps_done=0, attempts=[],
        ))
    with pytest.raises(IntegrityError, match="uq_baseline_generate_job_one_open_per_tool"):
        db_session.flush()
    nested.rollback()


@pytest.mark.integration
def test_a_new_generate_replaces_a_finished_one_and_deletes_its_inputs(
    admin_client, db_session, storage
):
    seed = _seed_framework_and_control(db_session)
    answer = _stub_ingest_response(seed["ctrl"].control_id)
    p1, p2 = _patches(_Calls([answer, answer]))
    with p1, p2:
        first = _start(admin_client).json()["id"]
        run_worker(db_session, storage)
        second = _start(admin_client).json()["id"]
    old = _get(admin_client, first)
    assert old["status"] == "replaced"
    assert old["result"] is None and not old["inputs_kept"]
    assert not [k for k in storage.files if k.startswith(f"generate-jobs/{first}/")]
    assert _get(admin_client, second)["status"] == "queued"


@pytest.mark.integration
def test_cancelling_a_queued_generate_deletes_its_inputs(admin_client, db_session, storage):
    seed = _seed_framework_and_control(db_session)
    p1, p2 = _patches(_Calls([_stub_ingest_response(seed["ctrl"].control_id)]))
    with p1, p2:
        job_id = _start(admin_client).json()["id"]
    r = admin_client.post(f"/admin/products/generate-jobs/{job_id}/cancel")
    assert r.status_code == 200
    assert r.json()["status"] == "cancelled" and not r.json()["inputs_kept"]
    assert not [k for k in storage.files if k.startswith(f"generate-jobs/{job_id}/")]
    assert run_worker(db_session, storage) == [], "a cancelled job must not run"


@pytest.mark.integration
def test_cancelling_a_running_generate_stops_it_before_the_next_call(
    admin_client, db_session, storage
):
    seed = _seed_framework_and_control(db_session)
    product = _existing_product(admin_client, db_session, seed)
    docs = [_web_page(db_session, storage, product, f"https://docs.v.com/{n}") for n in (1, 2)]

    def _cancel_during_page_one(call_number):
        if call_number == 2:  # the document call was 1; page one is 2
            db_session.execute(text(
                "UPDATE baseline_generate_job SET cancel_requested_at = now() "
                "WHERE status = 'running'"
            ))

    provider = _Calls(
        [_stub_ingest_response(seed["ctrl"].control_id), _web_answer(), _web_answer()],
        on_call=_cancel_during_page_one,
    )
    p1, p2 = _patches(provider)
    with p1, p2:
        job_id = _start_research(admin_client, product, docs).json()["id"]
        outcomes = run_worker(db_session, storage)
    assert outcomes == [{"job": job_id, "outcome": "cancelled"}]
    assert len(provider.timeouts) == 2, "page two must not be called after a cancel"
    job = _get(admin_client, job_id)
    assert job["status"] == "cancelled" and not job["inputs_kept"]


@pytest.mark.integration
def test_a_failure_names_its_step_and_retry_resumes_without_paying_twice(
    admin_client, db_session, storage
):
    seed = _seed_framework_and_control(db_session)
    product = _existing_product(admin_client, db_session, seed)
    docs = [_web_page(db_session, storage, product, f"https://docs.v.com/{n}") for n in (1, 2)]
    provider = _Calls([
        _stub_ingest_response(seed["ctrl"].control_id),
        _web_answer(),
        RuntimeError("Anthropic returned HTTP 529 (after one retry): overloaded"),
    ])
    p1, p2 = _patches(provider)
    with p1, p2:
        job_id = _start_research(admin_client, product, docs).json()["id"]
        run_worker(db_session, storage)
    job = _get(admin_client, job_id)
    assert job["status"] == "failed"
    assert job["failed_step"] == "Web page 2 of 2"
    assert "529" in job["error"]
    assert job["steps_done"] == 2 and job["retryable"] and job["inputs_kept"]
    assert provider.timeouts == [750, 120, 120]

    r = admin_client.post(f"/admin/products/generate-jobs/{job_id}/retry")
    assert r.status_code == 200 and r.json()["status"] == "queued"
    again = _Calls([_web_answer("AU.L2-3.3.2")])
    p1, p2 = _patches(again)
    with p1, p2:
        run_worker(db_session, storage)
    assert len(again.timeouts) == 1, "only the call that failed is made again"
    job = _get(admin_client, job_id)
    assert job["status"] == "succeeded", job["error"]
    assert job["result"]["research"]["pages_included"] == 2
    assert [a["failed_step"] for a in job["attempts"]] == ["Web page 2 of 2"]
    assert not job["inputs_kept"], "a research generate's inputs go when it succeeds"


@pytest.mark.integration
def test_a_worker_told_to_stop_records_the_step_it_was_on(admin_client, db_session, storage):
    _seed_framework_and_control(db_session)
    p1, p2 = _patches(_Calls([generate_jobs.WorkerStopping()]))
    with p1, p2:
        job_id = _start(admin_client).json()["id"]
        with pytest.raises(generate_jobs.WorkerStopping):
            run_worker(db_session, storage)
    job = _get(admin_client, job_id)
    assert job["status"] == "failed"
    assert job["failed_step"] == "Reading the documents"
    assert "worker was stopped" in job["error"] and job["retryable"]


@pytest.mark.integration
def test_a_running_job_whose_worker_died_is_recorded_failed(admin_client, db_session, storage):
    """What a SIGKILL leaves: 'running', and nobody holding its lock."""
    db_session.add(BaselineGenerateJob(
        kind="documents", product_key="orphan-tool", status="running", params={},
        inputs=[], steps_total=3, steps_done=1, step_label="Web page 1 of 2", attempts=[],
        started_at=datetime.now(UTC),
    ))
    db_session.flush()
    with as_the_worker(db_session):
        assert generate_jobs.run_next(storage) is None
    job = db_session.scalars(
        select(BaselineGenerateJob).where(BaselineGenerateJob.product_key == "orphan-tool")
    ).one()
    assert job.status == "failed"
    assert job.failed_step == "Web page 1 of 2"
    assert "killed or the host restarted" in job.error


@pytest.mark.integration
def test_a_job_body_reading_an_org_table_raises_wr001_rather_than_reading_nothing(
    admin_client, db_session, storage
):
    """The worker sets no org, because a generate reads only deployment-wide
    tables. A body that read an org-scoped one must fail saying why, not
    see an empty table. The contact exists, so an empty read would be a
    wrong answer, not a right one."""
    org = Organization(name=f"Wr001-{uuid.uuid4().hex[:8]}")
    db_session.add(org)
    db_session.flush()
    db_session.add(Contact(org_id=org.id, name="Somebody", email="s@example.com",
                           affiliation="customer"))
    db_session.flush()
    assert db_session.scalar(text("SELECT count(*) FROM contact")) >= 1, (
        "fixture must have a contact, or an empty read is indistinguishable"
    )
    seed = _seed_framework_and_control(db_session)
    p1, p2 = _patches(_Calls([_stub_ingest_response(seed["ctrl"].control_id)]))
    with p1, p2:
        job_id = _start(admin_client).json()["id"]

    def _reads_contacts(session):
        session.execute(select(Contact)).all()
        raise AssertionError("the read returned instead of raising WR001")

    with as_the_worker(db_session):
        outcome = generate_jobs.run_next(storage, provider_factory=_reads_contacts)
    assert outcome["outcome"] == "failed"
    job = _get(admin_client, job_id)
    assert "app.current_org is not set" in job["error"]


@pytest.mark.integration
def test_apply_attaches_the_inputs_as_the_tools_documents_and_deletes_the_copies(
    admin_client, db_session, storage
):
    import yaml as _yaml

    seed = _seed_framework_and_control(db_session)
    p1, p2 = _patches(_Calls([_stub_ingest_response(seed["ctrl"].control_id)]))
    with p1, p2:
        job_id = _start(admin_client, key="gen-apply").json()["id"]
        run_worker(db_session, storage)
    done = _get(admin_client, job_id)
    assert done["status"] == "succeeded", done["error"]
    data = _yaml.safe_load(done["result"]["yaml"])
    for c in data["controls"]:
        c["coverage_basis"] = "customer_system"
    r = admin_client.post(
        "/admin/products/import/apply",
        files={"file": ("r.yaml", _yaml.safe_dump(data).encode(), "application/x-yaml")},
        data={"generate_job_id": job_id},
    )
    assert r.status_code == 201, r.text
    product_id = uuid.UUID(r.json()["product_id"])
    docs = db_session.scalars(
        select(ProductDocument).where(ProductDocument.product_id == product_id)
    ).all()
    assert [d.title for d in docs] == ["crm.pdf"]
    assert storage.get_bytes(docs[0].storage_key) == _fake_pdf_bytes()
    assert not [k for k in storage.files if k.startswith(f"generate-jobs/{job_id}/")]
    job = _get(admin_client, job_id)
    assert job["status"] == "applied" and job["result"] is None

    again = admin_client.post(
        "/admin/products/import/apply",
        files={"file": ("r.yaml", _yaml.safe_dump(data).encode(), "application/x-yaml")},
        data={"generate_job_id": job_id},
    )
    assert again.status_code == 409, "an applied generate cannot be applied twice"


@pytest.mark.integration
def test_apply_refuses_a_generate_made_for_another_tool(admin_client, db_session, storage):
    import yaml as _yaml

    seed = _seed_framework_and_control(db_session)
    p1, p2 = _patches(_Calls([_stub_ingest_response(seed["ctrl"].control_id)]))
    with p1, p2:
        job_id = _start(admin_client, key="gen-one").json()["id"]
        run_worker(db_session, storage)
    done = _get(admin_client, job_id)
    assert done["status"] == "succeeded", done["error"]
    data = _yaml.safe_load(done["result"]["yaml"])
    data["product"]["key"] = "gen-two"
    for c in data["controls"]:
        c["coverage_basis"] = "customer_system"
    r = admin_client.post(
        "/admin/products/import/apply",
        files={"file": ("r.yaml", _yaml.safe_dump(data).encode(), "application/x-yaml")},
        data={"generate_job_id": job_id},
    )
    assert r.status_code == 422
    assert "gen-one" in r.json()["detail"]
    assert db_session.scalars(select(Product).where(Product.key == "gen-two")).first() is None


@pytest.mark.integration
def test_discarding_drops_the_result_and_the_inputs(admin_client, db_session, storage):
    seed = _seed_framework_and_control(db_session)
    p1, p2 = _patches(_Calls([_stub_ingest_response(seed["ctrl"].control_id)]))
    with p1, p2:
        job_id = _start(admin_client).json()["id"]
        run_worker(db_session, storage)
    r = admin_client.post(f"/admin/products/generate-jobs/{job_id}/discard")
    assert r.status_code == 200
    assert r.json()["status"] == "discarded" and not r.json()["inputs_kept"]
    assert not [k for k in storage.files if k.startswith(f"generate-jobs/{job_id}/")]
    assert admin_client.get("/admin/products/generate-jobs").json() == []


@pytest.mark.integration
def test_the_sweep_applies_each_lifetime_and_leaves_the_rest(db_session, storage):
    now = datetime.now(UTC)

    def _row(key, status, **kw):
        spec = {"name": "x.pdf", "mime": "application/pdf", "key": f"generate-jobs/{key}/0-x.pdf",
                "bytes": 3}
        storage.upload_file(spec["key"], b"abc", "application/pdf")
        job = BaselineGenerateJob(
            kind="documents", product_key=key, status=status, params={}, inputs=[spec],
            steps_total=1, steps_done=0, attempts=[], **kw,
        )
        db_session.add(job)
        return job

    stuck = _row("sweep-stuck", "queued", queued_at=now - timedelta(hours=2))
    waiting = _row("sweep-waiting", "queued", queued_at=now - timedelta(minutes=30))
    old_fail = _row("sweep-oldfail", "failed", finished_at=now - timedelta(days=4))
    new_fail = _row("sweep-newfail", "failed", finished_at=now - timedelta(days=2))
    old_done = _row("sweep-olddone", "succeeded", finished_at=now - timedelta(days=8),
                    result={"yaml": "x"})
    new_done = _row("sweep-newdone", "succeeded", finished_at=now - timedelta(days=6),
                    result={"yaml": "x"})
    db_session.flush()

    with as_the_worker(db_session):
        session = generate_jobs.SessionLocal()
        counts = generate_jobs.expire(session, storage, now=now)
        session.close()
    for j in (stuck, waiting, old_fail, new_fail, old_done, new_done):
        db_session.refresh(j)

    assert stuck.status == "failed" and "No worker picked this generate up" in stuck.error
    assert stuck.inputs, "a queue timeout keeps the inputs for Retry"
    assert waiting.status == "queued"
    assert old_fail.status == "expired" and old_fail.inputs == []
    assert "generate-jobs/sweep-oldfail/0-x.pdf" not in storage.files
    assert new_fail.status == "failed" and new_fail.inputs
    assert old_done.status == "expired" and old_done.result is None and old_done.inputs == []
    assert new_done.status == "succeeded" and new_done.result == {"yaml": "x"}
    assert counts["queue_timeouts"] >= 1 and counts["failed_expired"] >= 1
    assert counts["results_expired"] >= 1
