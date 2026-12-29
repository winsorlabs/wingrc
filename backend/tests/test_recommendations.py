"""Tool Import T.2 with a database: the recommendation record a generate
writes (app/recommendations.py, migration 0082), what a screen reads back,
that the whole pass writes nothing but its job and its record, and that
the record goes wherever its generate's result goes.

The worker runs in-process, as wingrc_app with no org set
(tests/generate_job_support.py).
"""
from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from app import generate_jobs
from app.auth import get_current_user
from app.db import get_session
from app.engine import start_assessment
from app.main import app
from app.models import (
    Assessment,
    Base,
    BaselineControl,
    BaselineGenerateJob,
    BaselineRecommendation,
    ControlState,
    ControlStateHistory,
    Organization,
    Product,
)
from tests.conftest import _app_session, _authed, _grant
from tests.generate_job_support import SharedStorage, as_the_worker, run_worker, use_shared_storage
from tests.test_admin_products import _fake_pdf_bytes, _seed_framework_and_control
from tests.test_generate_jobs import (
    _Calls,
    _existing_product,
    _get,
    _start,
    _start_research,
    _web_answer,
    _web_page,
)

CRM = (
    "Customer Responsibility Matrix. The agent records every logon on enrolled "
    "endpoints and forwards it to the console. The customer reviews the alerts "
    "the console raises. Single sign-on to the vendor portal is enforced by the "
    "vendor for its own staff."
)
STRICT_QUOTE = "The agent records every logon on enrolled endpoints"
HYPHEN_QUOTE = "Single signon to the vendor portal is enforced"
NOTED_QUOTE = "The customer reviews the alerts [AU.L2-3.3.1[a]] the console raises"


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


def _answer(control_id, *, classification="provider_satisfies", basis="customer_system",
            quotes=(STRICT_QUOTE,)):
    return json.dumps({
        "product": {"name": "Rec Tool", "provider": "Acme", "role": "Logs."},
        "controls": [{
            "control": control_id,
            "objectives": ["a"],
            "classification": classification,
            "coverage_basis": basis,
            "reasoning": "The agent runs on the customer's endpoints.",
            "citations": [
                {"source": "crm.pdf", "quote": q, "label": "customer_systems"} for q in quotes
            ],
            "provider_contribution": "Records logons.",
            "customer_action": "Reviews alerts.",
            "evidence": [{"artifact": "Log export", "type": "export"}],
        }],
    })


def _patches(provider):
    return (
        patch("app.routers.admin_products.get_ai_provider", return_value=provider),
        patch("app.importers.document.extract_text", return_value=CRM),
    )


def _generate(admin_client, db_session, storage, answers, key="rec-tool"):
    p1, p2 = _patches(_Calls(answers))
    with p1, p2:
        post = _start(admin_client, key=key)
        assert post.status_code == 202, post.text
        run_worker(db_session, storage)
    job = _get(admin_client, post.json()["id"])
    assert job["status"] == "succeeded", (
        f"fixture must generate, or these tests prove nothing: {job['error']}"
    )
    return job


def _record(db_session, job_id) -> BaselineRecommendation | None:
    db_session.expire_all()
    return db_session.scalars(
        select(BaselineRecommendation).where(
            BaselineRecommendation.generate_job_id == uuid.UUID(job_id)
        )
    ).first()


# ---------------------------------------------------------------------------
# The record, and what a screen reads
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_a_generate_writes_its_recommendation_and_the_screen_reads_it_back(
    admin_client, db_session, storage, fake_msp_admin
):
    seed = _seed_framework_and_control(db_session)
    cid = seed["ctrl"].control_id
    job = _generate(
        admin_client, db_session, storage,
        [_answer(cid, quotes=(STRICT_QUOTE, NOTED_QUOTE))],
    )

    rec = _record(db_session, job["id"])
    assert rec is not None
    assert (rec.product_key, rec.route, rec.model) == (
        "rec-tool", "documents", "anthropic:stub-model",
    )
    assert rec.run_by == fake_msp_admin.id
    assert rec.product_id is None and rec.applied_at is None
    import hashlib

    assert rec.sources == [{
        "id": "crm.pdf", "kind": "document", "chars": len(CRM), "vendor_documentation": None,
        "sha256": hashlib.sha256(_fake_pdf_bytes()).hexdigest(),
    }]

    r = admin_client.get(f"/admin/products/generate-jobs/{job['id']}/recommendation")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["generate_job_id"] == job["id"] and body["model"] == "anthropic:stub-model"
    assert body["rows"] == [{
        "row_index": 0,
        "control": [cid],
        "classification": "provider_satisfies",
        "coverage_basis": "customer_system",
        "reasoning": "The agent runs on the customer's endpoints.",
        "citations": [
            {"source": "crm.pdf", "quote": STRICT_QUOTE, "verified": True,
             "outcome": "verified", "claimed_label": "customer_systems"},
            {"source": "crm.pdf", "quote": NOTED_QUOTE, "verified": False,
             "outcome": "not_found", "claimed_label": "customer_systems"},
        ],
        "held_back": [{
            "code": "H5",
            "reason": "Provider satisfies, on the customer's systems, with no verified "
                      "citation from the vendor's documentation.",
        }],
    }]

    # The recommended coverage basis is in the record and not in the row.
    row = job["result"]["controls"][0]
    assert row["classification"] == "provider_satisfies" and row["coverage_basis"] is None
    assert "coverage_basis" not in job["result"]["yaml"]


@pytest.mark.integration
def test_the_screen_is_not_told_which_pass_verified_a_citation(
    admin_client, db_session, storage
):
    """Which comparison matched is kept in the record, for whoever later
    asks whether seeing through hyphens was sound, and is not a reviewer's
    to weigh (recommendations.py's docstring)."""
    seed = _seed_framework_and_control(db_session)
    job = _generate(
        admin_client, db_session, storage,
        [_answer(seed["ctrl"].control_id, quotes=(STRICT_QUOTE, HYPHEN_QUOTE))],
    )
    stored = [c["matched_by"] for c in _record(db_session, job["id"]).rows[0]["citations"]]
    assert stored == ["strict", "hyphens_dropped"], (
        "the record must say which pass matched, or this test proves nothing"
    )
    r = admin_client.get(f"/admin/products/generate-jobs/{job['id']}/recommendation")
    assert [c["verified"] for c in r.json()["rows"][0]["citations"]] == [True, True]
    assert "matched_by" not in r.text and "hyphens_dropped" not in r.text


@pytest.mark.integration
def test_a_generate_that_has_not_succeeded_has_no_recommendation(admin_client, db_session):
    seed = _seed_framework_and_control(db_session)
    p1, p2 = _patches(_Calls([_answer(seed["ctrl"].control_id)]))
    with p1, p2:
        job_id = _start(admin_client, key="rec-queued").json()["id"]
    r = admin_client.get(f"/admin/products/generate-jobs/{job_id}/recommendation")
    assert r.status_code == 404
    missing = admin_client.get(f"/admin/products/generate-jobs/{uuid.uuid4()}/recommendation")
    assert missing.status_code == 404


@pytest.mark.integration
def test_a_changed_value_is_held_back_against_the_tools_current_version(
    admin_client, db_session, storage
):
    """H4 reads the mapping the tool has now: provider_satisfies on the
    customer's systems (the fixture's file), against a recommended shared."""
    seed = _seed_framework_and_control(db_session)
    cid = seed["ctrl"].control_id
    _existing_product(admin_client, db_session, seed, key="rec-existing")
    job = _generate(
        admin_client, db_session, storage,
        [_answer(cid, classification="shared")], key="rec-existing",
    )
    r = admin_client.get(f"/admin/products/generate-jobs/{job['id']}/recommendation")
    assert [h["code"] for h in r.json()["rows"][0]["held_back"]] == ["H4"]

    same = _generate(
        admin_client, db_session, storage,
        [_answer(cid, classification="provider_satisfies")], key="rec-existing",
    )
    r = admin_client.get(f"/admin/products/generate-jobs/{same['id']}/recommendation")
    assert [h["code"] for h in r.json()["rows"][0]["held_back"]] == ["H5"]


@pytest.mark.integration
def test_research_that_disagrees_holds_the_row_and_its_own_rows_have_no_recommendation(
    admin_client, db_session, storage
):
    seed = _seed_framework_and_control(db_session)
    cid = seed["ctrl"].control_id
    other = _seed_framework_and_control(db_session)["ctrl"].control_id
    product = _existing_product(admin_client, db_session, seed, key="rec-research")
    pages = [
        _web_page(db_session, storage, product, "https://docs.example.com/a"),
        _web_page(db_session, storage, product, "https://docs.example.com/b"),
    ]
    provider = _Calls([
        _answer(cid, classification="shared"),
        _web_answer(cid),  # provider_satisfies for the document's own control
        _web_answer(other),  # a control the document does not have
    ])
    p1, p2 = _patches(provider)
    with p1, p2:
        post = _start_research(admin_client, product, pages)
        assert post.status_code == 202, post.text
        run_worker(db_session, storage)
    job = _get(admin_client, post.json()["id"])
    assert job["status"] == "succeeded", job["error"]
    assert [c["control"] for c in job["result"]["controls"]] == [[cid], [other]], (
        "fixture must add one row from the web, or this test proves nothing"
    )
    rows = admin_client.get(
        f"/admin/products/generate-jobs/{job['id']}/recommendation"
    ).json()["rows"]
    assert [r["control"] for r in rows] == [[cid]], "a web row has no recommendation"
    assert [h["code"] for h in rows[0]["held_back"]] == ["H1", "H4"]
    assert _record(db_session, job["id"]).route == "documents_with_research"


# ---------------------------------------------------------------------------
# Nothing in T.2 writes
# ---------------------------------------------------------------------------

_MAY_CHANGE = {"baseline_generate_job", "baseline_recommendation", "audit_log"}


def _counts(db_session) -> dict[str, int]:
    return {
        t.name: db_session.execute(select(func.count()).select_from(t)).scalar_one()
        for t in Base.metadata.sorted_tables
    }


def _snapshot(db_session, assessment_id) -> dict:
    db_session.expire_all()
    return {
        "baseline_control": sorted(
            (str(b.id), b.classification, b.coverage_basis, str(b.baseline_version_id))
            for b in db_session.scalars(select(BaselineControl))
        ),
        "control_state": sorted(
            (str(c.id), c.status, c.responsibility)
            for c in db_session.scalars(
                select(ControlState).where(ControlState.assessment_id == assessment_id)
            )
        ),
        "history": db_session.execute(
            select(func.count()).select_from(ControlStateHistory)
        ).scalar_one(),
        "sprs": db_session.get(Assessment, assessment_id).sprs_score,
        "version": db_session.scalars(
            select(Product.current_version_id).where(Product.key == "rec-live")
        ).one(),
    }


@pytest.mark.integration
def test_a_generate_with_recommendations_writes_only_its_job_and_its_record(
    admin_client, db_session, storage, fake_msp_admin
):
    """The held-back computation looks as if it should act, and it does
    not. A tool a tenant has activated is generated again, with a
    recommendation that differs from its mapping, and read back: its
    baseline rows, the tenant's control states, their history and the SPRS
    score are as they were, and no other table gained or lost a row."""
    seed = _seed_framework_and_control(db_session)
    cid = seed["ctrl"].control_id
    product = _existing_product(admin_client, db_session, seed, key="rec-live")
    org = Organization(id=fake_msp_admin.org_id, name=f"RecOrg-{uuid.uuid4().hex[:6]}")
    db_session.add(org)
    db_session.flush()
    _grant(db_session, fake_msp_admin)
    assessment = start_assessment(
        db_session, org_id=org.id, framework_id=product.framework_id, name="Rec Test"
    )
    db_session.flush()
    assert admin_client.post(f"/admin/products/{product.id}/publish").status_code == 200
    act = admin_client.post(
        f"/orgs/{org.id}/assessments/{assessment.id}/products/{product.id}/activate"
    )
    assert act.status_code == 200, act.text
    before = _snapshot(db_session, assessment.id)
    assert ("pending_evidence" in {s[1] for s in before["control_state"]}), (
        "fixture must have the tool credited on this tenant, or this test proves nothing"
    )
    counts_before = _counts(db_session)

    job = _generate(
        admin_client, db_session, storage,
        [_answer(cid, classification="customer_owns", basis=None, quotes=(NOTED_QUOTE,))],
        key="rec-live",
    )
    r = admin_client.get(f"/admin/products/generate-jobs/{job['id']}/recommendation")
    assert r.status_code == 200
    assert [h["code"] for h in r.json()["rows"][0]["held_back"]] == ["H2", "H4"], (
        "the recommendation must differ from the mapping and be held back, "
        "or this test proves nothing"
    )

    assert _snapshot(db_session, assessment.id) == before
    counts_after = _counts(db_session)
    changed = {t for t in counts_after if counts_after[t] != counts_before[t]}
    assert changed <= _MAY_CHANGE, f"a generate wrote to {sorted(changed - _MAY_CHANGE)}"
    assert counts_after["baseline_recommendation"] == counts_before["baseline_recommendation"] + 1


# ---------------------------------------------------------------------------
# How long a record lives: with its generate's result
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_discarding_a_generate_deletes_its_recommendation(admin_client, db_session, storage):
    seed = _seed_framework_and_control(db_session)
    job = _generate(admin_client, db_session, storage, [_answer(seed["ctrl"].control_id)])
    assert _record(db_session, job["id"]) is not None, "fixture must have written one"
    r = admin_client.post(f"/admin/products/generate-jobs/{job['id']}/discard")
    assert r.status_code == 200, r.text
    assert _record(db_session, job["id"]) is None
    gone = admin_client.get(f"/admin/products/generate-jobs/{job['id']}/recommendation")
    assert gone.status_code == 404


@pytest.mark.integration
def test_a_newer_generate_replaces_the_recommendation_with_its_own(
    admin_client, db_session, storage
):
    seed = _seed_framework_and_control(db_session)
    cid = seed["ctrl"].control_id
    first = _generate(admin_client, db_session, storage, [_answer(cid)])
    assert _record(db_session, first["id"]) is not None, "fixture must have written one"
    second = _generate(admin_client, db_session, storage, [_answer(cid, classification="shared")])
    assert _record(db_session, first["id"]) is None
    assert _record(db_session, second["id"]).rows[0]["classification"] == "shared"


@pytest.mark.integration
def test_applying_a_generate_keeps_its_recommendation_and_says_so(
    admin_client, db_session, storage
):
    seed = _seed_framework_and_control(db_session)
    job = _generate(
        admin_client, db_session, storage, [_answer(seed["ctrl"].control_id)], key="rec-apply"
    )
    data = yaml.safe_load(job["result"]["yaml"])
    for c in data["controls"]:
        c["coverage_basis"] = "customer_system"
    r = admin_client.post(
        "/admin/products/import/apply",
        files={"file": ("r.yaml", yaml.safe_dump(data).encode(), "application/x-yaml")},
        data={"generate_job_id": job["id"]},
    )
    assert r.status_code == 201, r.text
    rec = _record(db_session, job["id"])
    assert rec is not None and rec.applied_at is not None
    assert str(rec.product_id) == r.json()["product_id"]
    assert _get(admin_client, job["id"])["result"] is None, "the result itself is dropped"


@pytest.mark.integration
def test_the_sweep_deletes_an_expired_results_recommendation_and_no_other(db_session, storage):
    now = datetime.now(UTC)

    def _job(key, finished):
        job = BaselineGenerateJob(
            kind="documents", product_key=key, status="succeeded", params={}, inputs=[],
            steps_total=1, steps_done=1, attempts=[], finished_at=finished, result={"yaml": "x"},
        )
        db_session.add(job)
        db_session.flush()
        db_session.add(BaselineRecommendation(
            generate_job_id=job.id, product_key=key, route="documents", model="m",
            sources=[], rows=[],
        ))
        return job

    old = _job("rec-old", now - timedelta(days=8))
    new = _job("rec-new", now - timedelta(days=6))
    db_session.flush()
    with as_the_worker(db_session):
        session = generate_jobs.SessionLocal()
        generate_jobs.expire(session, storage, now=now)
        session.close()
    assert _record(db_session, str(old.id)) is None
    assert _record(db_session, str(new.id)) is not None


@pytest.mark.integration
def test_the_table_is_deployment_wide_and_the_worker_reads_it_with_no_org(db_session):
    """No org_id and no RLS, like the job it belongs to: the worker, which
    sets no org, must see every row rather than none."""
    job = BaselineGenerateJob(
        kind="documents", product_key="rec-rls", status="succeeded", params={}, inputs=[],
        steps_total=1, steps_done=1, attempts=[],
    )
    db_session.add(job)
    db_session.flush()
    db_session.add(BaselineRecommendation(
        generate_job_id=job.id, product_key="rec-rls", route="documents", model="m",
        sources=[], rows=[],
    ))
    db_session.flush()
    with as_the_worker(db_session):
        session = generate_jobs.SessionLocal()
        seen = session.execute(
            text("SELECT count(*) FROM baseline_recommendation WHERE generate_job_id = :j"),
            {"j": job.id},
        ).scalar_one()
        session.close()
    assert seen == 1
