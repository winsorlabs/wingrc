"""Tool Import T.3's backend: how each row of an applied mapping was
decided (app/baseline_provenance.py, migration 0083), what an apply is
refused for, and that provenance is kept on the row and copied forward.

The first half is pure. The second half applies through the route, with a
database and the worker in-process (tests/generate_job_support.py).
"""
from __future__ import annotations

import json
import uuid

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.auth import get_current_user
from app.baseline_provenance import (
    ClaimsError,
    RowDecision,
    decide,
    parse_claims,
)
from app.db import get_session
from app.engine import start_assessment
from app.main import app
from app.models import (
    Assessment,
    AuditLog,
    BaselineControl,
    ControlState,
    ControlStateHistory,
    Organization,
    Product,
)
from app.recommendation_check import HELD_BACK_REASONS
from app.seeds.baselines import _seed_product
from tests.conftest import _app_session, _authed, _grant
from tests.generate_job_support import SharedStorage, use_shared_storage
from tests.test_admin_products import _seed_framework_and_control, _valid_yaml
from tests.test_generate_jobs import _existing_product
from tests.test_recommendations import STRICT_QUOTE, _answer, _generate, _record

REC_ID = uuid.UUID("00000000-0000-0000-0000-0000000000aa")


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


def _row(classification="shared", basis="customer_system", control="AC.L2-3.1.1"):
    row = {"control": [control], "classification": classification}
    if basis is not None:
        row["coverage_basis"] = basis
    return row


def _rec(classification="shared", basis="customer_system", held=(), control="AC.L2-3.1.1", idx=0):
    return {
        "row_index": idx,
        "control": [control],
        "classification": classification,
        "coverage_basis": basis,
        "reasoning": "r",
        "citations": [{"source_id": "crm.pdf", "quote": "q", "outcome": "verified"}],
        "held_back": list(held),
    }


def _decide(rows, claims, recs, *, from_generate=True):
    return decide(
        controls=rows,
        claims=claims,
        from_generate=from_generate,
        recommendation_id=REC_ID if recs is not None else None,
        recommended_rows=recs,
    )


# ---------------------------------------------------------------------------
# The claims field
# ---------------------------------------------------------------------------


def test_no_decisions_field_is_no_claims_and_an_empty_list_is_a_wizard_with_none():
    assert parse_claims("") is None
    assert parse_claims(None) is None
    assert parse_claims("[]") == {}
    assert parse_claims('[{"row_index": 2, "how": "bulk_accepted"}]') == {2: "bulk_accepted"}


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        '{"row_index": 0, "how": "bulk_accepted"}',
        '[{"row_index": 0}]',
        '[{"row_index": "0", "how": "bulk_accepted"}]',
        '[{"row_index": true, "how": "bulk_accepted"}]',
        '[{"row_index": -1, "how": "bulk_accepted"}]',
        '[{"row_index": 0, "how": "authored_in_file"}]',
        '[{"row_index": 0, "how": "accepted"}]',
        '[{"row_index": 0, "how": "bulk_accepted"}, {"row_index": 0, "how": "chosen_by_person"}]',
    ],
)
def test_a_malformed_claim_is_refused(raw):
    with pytest.raises(ClaimsError):
        parse_claims(raw)


def test_a_claim_cannot_say_anything_about_a_coverage_basis():
    """A coverage basis is never bulk-accepted (Jarrod, 2026-11-18). A
    claim is about the classification only, so one that carries any other
    field is refused rather than ignored."""
    for extra in ("coverage_basis", "coverage_basis_how", "decided_by"):
        raw = json.dumps([{"row_index": 0, "how": "bulk_accepted", extra: "bulk_accepted"}])
        with pytest.raises(ClaimsError):
            parse_claims(raw)


# ---------------------------------------------------------------------------
# What a row is recorded as
# ---------------------------------------------------------------------------


def test_a_file_with_no_claims_is_authored_in_file():
    out, refused, problems = _decide([_row(), _row()], None, None, from_generate=False)
    assert [out[i].how for i in (0, 1)] == ["authored_in_file", "authored_in_file"]
    assert refused == [] and problems == []


def test_a_row_equal_to_its_recommendation_that_nobody_claimed_is_not_recorded():
    """The server cannot tell whether a person read it, so it does not say
    a person chose it."""
    out, refused, _ = _decide([_row()], {}, [_rec()])
    assert out[0] == RowDecision(None, REC_ID)
    assert refused == []
    # The same with no decisions field at all, from a generate.
    out, _, _ = _decide([_row()], None, [_rec()])
    assert out[0].how is None


def test_a_row_that_differs_from_its_recommendation_is_chosen_by_a_person():
    out, _, _ = _decide([_row("customer_owns", None)], {}, [_rec("shared")])
    assert out[0].how == "chosen_by_person" and out[0].citations is None
    # A different coverage basis is a different answer too.
    out, _, _ = _decide([_row("shared", "platform_only")], {}, [_rec("shared", "customer_system")])
    assert out[0].how == "chosen_by_person"


def test_a_row_with_no_recommendation_is_chosen_by_a_person():
    out, _, _ = _decide([_row()], {}, [])
    assert out[0] == RowDecision("chosen_by_person", None)
    # A structured edit, with no generate.
    out, _, _ = _decide([_row()], {}, None, from_generate=False)
    assert out[0] == RowDecision("chosen_by_person", None)


def test_a_person_may_say_they_chose_the_recommended_value():
    out, refused, _ = _decide([_row()], {0: "chosen_by_person"}, [_rec()])
    assert out[0].how == "chosen_by_person" and refused == []


def test_an_accepted_row_keeps_the_recommendation_and_its_citations():
    rec = _rec("customer_owns", None)
    out, refused, _ = _decide([_row("customer_owns", None)], {0: "bulk_accepted"}, [rec])
    assert refused == []
    assert out[0] == RowDecision("bulk_accepted", REC_ID, rec["citations"])


def test_bulk_accept_settles_the_classification_and_leaves_the_coverage_basis_to_a_person():
    """A shared row accepted in bulk with a coverage basis that is not the
    recommended one is fine: bulk accept never said anything about it."""
    out, refused, _ = _decide(
        [_row("shared", "platform_only")], {0: "bulk_accepted"}, [_rec("shared", "customer_system")]
    )
    assert refused == [] and out[0].how == "bulk_accepted"


# ---------------------------------------------------------------------------
# What is refused
# ---------------------------------------------------------------------------

# Written out: the held-back reasons of recommendation_check.HELD_BACK_REASONS
# as of 2026-12-31. H7 went with `assists`. A reason added there without a
# line here fails test_the_list_of_reasons_below_is_the_whole_list.
_EVERY_REASON = ["H1", "H2", "H3", "H4", "H5", "H6", "H8"]


def test_the_list_of_reasons_below_is_the_whole_list():
    assert sorted(HELD_BACK_REASONS) == _EVERY_REASON


@pytest.mark.parametrize("code", ["H1", "H2", "H3", "H4", "H5", "H6", "H8"])
def test_a_row_held_back_for_any_reason_cannot_be_bulk_accepted(code):
    out, refused, _ = _decide([_row()], {0: "bulk_accepted"}, [_rec(held=[code])])
    assert [(r.row_index, r.code, r.held_back) for r in refused] == [(0, "held_back", (code,))]
    assert 0 not in out, "a refused row gets nothing to store"


def test_a_row_held_back_for_h5_cannot_be_bulk_accepted_on_its_own_terms():
    """H5 is provider_satisfies on the customer's systems with no verified
    citation from vendor documentation: the combination that activates
    coverage. It is refused twice over, as held back and as
    provider_satisfies."""
    _, refused, _ = _decide(
        [_row("provider_satisfies")],
        {0: "bulk_accepted"},
        [_rec("provider_satisfies", held=["H5"])],
    )
    assert sorted(r.code for r in refused) == ["held_back", "provider_satisfies_never_bulk"]


def test_provider_satisfies_is_never_bulk_accepted_even_when_nothing_held_it_back():
    _, refused, _ = _decide(
        [_row("provider_satisfies")], {0: "bulk_accepted"}, [_rec("provider_satisfies", held=[])]
    )
    assert [r.code for r in refused] == ["provider_satisfies_never_bulk"]


def test_a_held_back_row_and_provider_satisfies_can_each_be_accepted_on_their_own_row():
    out, refused, _ = _decide(
        [_row(), _row("provider_satisfies", control="AC.L2-3.1.2")],
        {0: "accepted_individually", 1: "accepted_individually"},
        [
            _rec(held=["H2", "H4"]),
            _rec("provider_satisfies", held=["H5"], control="AC.L2-3.1.2", idx=1),
        ],
    )
    assert refused == []
    assert [out[i].how for i in (0, 1)] == ["accepted_individually", "accepted_individually"]


@pytest.mark.parametrize("how", ["bulk_accepted", "accepted_individually"])
def test_an_accepted_row_must_have_the_recommended_classification(how):
    _, refused, _ = _decide([_row("customer_owns", None)], {0: how}, [_rec("shared")])
    assert [r.code for r in refused] == ["classification_differs"]


def test_a_row_accepted_on_its_own_must_have_the_recommended_coverage_basis():
    _, refused, _ = _decide(
        [_row("shared", "customer_system")],
        {0: "accepted_individually"},
        [_rec("shared", "platform_only")],
    )
    assert [r.code for r in refused] == ["coverage_basis_differs"]


@pytest.mark.parametrize("how", ["bulk_accepted", "accepted_individually"])
def test_an_accepted_row_needs_a_generate_that_has_a_recommendation(how):
    _, refused, _ = _decide([_row()], {0: how}, None, from_generate=False)
    assert [r.code for r in refused] == ["no_recommendation_record"]
    _, refused, _ = _decide([_row()], {0: how}, None, from_generate=True)
    assert [r.code for r in refused] == ["no_recommendation_record"]


@pytest.mark.parametrize("how", ["bulk_accepted", "accepted_individually"])
def test_an_accepted_row_must_be_the_row_the_recommendation_was_for(how):
    # Another position.
    _, refused, _ = _decide([_row(), _row()], {1: how}, [_rec(idx=0)])
    assert [(r.row_index, r.code) for r in refused] == [(1, "no_recommendation_for_row")]
    # The same position, and a control changed since.
    _, refused, _ = _decide([_row(control="AC.L2-3.1.2")], {0: how}, [_rec()])
    assert [r.code for r in refused] == ["no_recommendation_for_row"]


def test_a_claim_for_a_row_that_is_not_there_is_a_problem():
    _, refused, problems = _decide([_row()], {3: "chosen_by_person"}, [_rec()])
    assert refused == [] and problems == ["A decision names row 3, and there are 1 rows."]


# ---------------------------------------------------------------------------
# Through the route, with a database
# ---------------------------------------------------------------------------


def _apply(admin_client, data, *, job=None, decisions=None):
    form = {}
    if job is not None:
        form["generate_job_id"] = job["id"]
    if decisions is not None:
        form["decisions"] = json.dumps(decisions)
    return admin_client.post(
        "/admin/products/import/apply",
        files={"file": ("r.yaml", yaml.safe_dump(data).encode(), "application/x-yaml")},
        data=form,
    )


def _reviewed(job, basis="customer_system"):
    data = yaml.safe_load(job["result"]["yaml"])
    for c in data["controls"]:
        if c["classification"] != "customer_owns":
            c["coverage_basis"] = basis
    return data


def _rows(db_session, key) -> list[BaselineControl]:
    db_session.expire_all()
    product = db_session.scalars(select(Product).where(Product.key == key)).one()
    return list(
        db_session.scalars(
            select(BaselineControl)
            .where(BaselineControl.baseline_version_id == product.current_version_id)
            .order_by(BaselineControl.id)
        )
    )


@pytest.mark.integration
def test_a_bulk_accepted_row_the_run_held_back_is_refused_and_nothing_is_written(
    admin_client, db_session, storage
):
    """The server reads its stored run. H4 here: the tool exists with
    provider_satisfies, and the generate recommends shared."""
    seed = _seed_framework_and_control(db_session)
    cid = seed["ctrl"].control_id
    _existing_product(admin_client, db_session, seed, key="prov-held")
    before = [(r.id, r.decided_how) for r in _rows(db_session, "prov-held")]
    job = _generate(
        admin_client, db_session, storage, [_answer(cid, classification="shared")], key="prov-held"
    )
    assert _record(db_session, job["id"]).rows[0]["held_back"] == ["H4"], (
        "fixture must be held back, or this test proves nothing"
    )
    r = _apply(
        admin_client, _reviewed(job), job=job, decisions=[{"row_index": 0, "how": "bulk_accepted"}]
    )
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail["refused"] == [{
        "row_index": 0,
        "control": [cid],
        "code": "held_back",
        "reason": "It is marked as accepted in bulk, but its recommendation was held back.",
        "held_back": [{"code": "H4", "reason": HELD_BACK_REASONS["H4"]}],
    }]
    assert cid in detail["problems"][0] and HELD_BACK_REASONS["H4"] in detail["problems"][0]
    assert [(r.id, r.decided_how) for r in _rows(db_session, "prov-held")] == before
    assert _record(db_session, job["id"]).applied_at is None, "the generate is still open"

    # The same row, accepted on its own: a person looked at it.
    ok = _apply(
        admin_client, _reviewed(job), job=job,
        decisions=[{"row_index": 0, "how": "accepted_individually"}],
    )
    assert ok.status_code == 201, ok.text
    assert ok.json()["decided"] == {"accepted_individually": 1}


@pytest.mark.integration
def test_provider_satisfies_is_refused_in_bulk_through_the_route(admin_client, db_session, storage):
    seed = _seed_framework_and_control(db_session)
    job = _generate(
        admin_client, db_session, storage, [_answer(seed["ctrl"].control_id)], key="prov-ps"
    )
    assert _record(db_session, job["id"]).rows[0]["held_back"] == [], (
        "fixture must not be held back, or this test shows the held-back refusal instead"
    )
    r = _apply(
        admin_client, _reviewed(job), job=job, decisions=[{"row_index": 0, "how": "bulk_accepted"}]
    )
    assert r.status_code == 422, r.text
    assert [x["code"] for x in r.json()["detail"]["refused"]] == ["provider_satisfies_never_bulk"]
    assert db_session.scalars(select(Product).where(Product.key == "prov-ps")).first() is None


@pytest.mark.integration
def test_the_database_refuses_a_bulk_accepted_provider_satisfies_row(db_session):
    """The same rule where no code path can get round it."""
    seed = _seed_framework_and_control(db_session)
    data = {
        "product": {"key": "prov-ck", "name": "N", "provider": "P", "category": "siem"},
        "controls": [{
            "control": seed["ctrl"].control_id, "objectives": ["a"],
            "classification": "provider_satisfies", "coverage_basis": "customer_system",
        }],
    }
    with pytest.raises(IntegrityError, match="ck_baseline_control_no_bulk_provider_satisfies"):
        with db_session.begin_nested():
            _seed_product(
                db_session, seed["fw"], {seed["ctrl"].control_id: seed["ctrl"]}, data,
                decisions={0: RowDecision("bulk_accepted")},
            )


@pytest.mark.integration
def test_an_accepted_row_is_stored_with_who_when_which_run_and_its_citations(
    admin_client, db_session, storage, fake_msp_admin
):
    seed = _seed_framework_and_control(db_session)
    cid = seed["ctrl"].control_id
    job = _generate(
        admin_client, db_session, storage,
        [_answer(cid, classification="customer_owns", basis=None)], key="prov-ok",
    )
    r = _apply(
        admin_client, _reviewed(job), job=job, decisions=[{"row_index": 0, "how": "bulk_accepted"}]
    )
    assert r.status_code == 201, r.text
    assert r.json()["decided"] == {"bulk_accepted": 1}
    rec = _record(db_session, job["id"])
    (row,) = _rows(db_session, "prov-ok")
    assert row.decided_how == "bulk_accepted"
    assert row.decided_by == fake_msp_admin.id
    assert row.decided_at is not None
    assert row.recommendation_id == rec.id
    assert [c["quote"] for c in row.accepted_citations] == [STRICT_QUOTE]
    assert row.accepted_citations == rec.rows[0]["citations"]

    audit = db_session.scalars(
        select(AuditLog).where(
            AuditLog.action == "product.import", AuditLog.entity_id == row.product_id
        )
    ).one()
    assert audit.after_value["decided"] == {"bulk_accepted": 1}
    assert audit.after_value["recommendation_id"] == str(rec.id)
    assert audit.actor == str(fake_msp_admin.id)


@pytest.mark.integration
def test_who_decided_is_the_session_never_the_body(admin_client, db_session, storage):
    seed = _seed_framework_and_control(db_session)
    job = _generate(
        admin_client, db_session, storage,
        [_answer(seed["ctrl"].control_id, classification="customer_owns", basis=None)],
        key="prov-actor",
    )
    r = _apply(
        admin_client, _reviewed(job), job=job,
        decisions=[{"row_index": 0, "how": "bulk_accepted", "decided_by": str(uuid.uuid4())}],
    )
    assert r.status_code == 422, r.text
    assert "exactly" in r.json()["detail"]["problems"][0]


@pytest.mark.integration
def test_what_an_apply_records_when_nobody_claims_anything(admin_client, db_session, storage):
    seed = _seed_framework_and_control(db_session)
    cid = seed["ctrl"].control_id

    # A yaml file, no generate and no decisions field: authored in a file.
    _existing_product(admin_client, db_session, seed, key="prov-file")
    (row,) = _rows(db_session, "prov-file")
    assert (row.decided_how, row.recommendation_id) == ("authored_in_file", None)
    assert row.decided_by is not None and row.decided_at is not None

    # A generate applied as recommended, with no claim: not recorded.
    job = _generate(admin_client, db_session, storage, [_answer(cid)], key="prov-quiet")
    r = _apply(admin_client, _reviewed(job), job=job)
    assert r.status_code == 201, r.text
    assert r.json()["decided"] == {"not_recorded": 1}
    (row,) = _rows(db_session, "prov-quiet")
    assert (row.decided_how, row.decided_by, row.decided_at) == (None, None, None)
    assert row.recommendation_id == _record(db_session, job["id"]).id
    assert row.accepted_citations is None

    # A generate whose row a person changed, with no claim: a person chose.
    job = _generate(admin_client, db_session, storage, [_answer(cid)], key="prov-changed")
    data = _reviewed(job)
    data["controls"][0]["classification"] = "shared"
    r = _apply(admin_client, data, job=job, decisions=[])
    assert r.status_code == 201, r.text
    (row,) = _rows(db_session, "prov-changed")
    assert row.decided_how == "chosen_by_person" and row.accepted_citations is None


@pytest.mark.integration
def test_an_unchanged_rows_provenance_is_copied_forward(
    admin_client, db_session, storage, fake_msp_admin
):
    """A later version copies provenance for a row whose classification
    and coverage basis did not change, and writes it anew for one that
    did. A bulk-accepted row stays bulk-accepted through an edit of its
    note."""
    seed = _seed_framework_and_control(db_session)
    cid = seed["ctrl"].control_id
    job = _generate(
        admin_client, db_session, storage,
        [_answer(cid, classification="shared")], key="prov-fwd",
    )
    data = _reviewed(job)
    r = _apply(admin_client, data, job=job, decisions=[{"row_index": 0, "how": "bulk_accepted"}])
    assert r.status_code == 201, r.text
    (v1,) = _rows(db_session, "prov-fwd")
    assert v1.decided_how == "bulk_accepted"
    first = (v1.decided_how, v1.decided_by, v1.decided_at, v1.recommendation_id,
             v1.accepted_citations)

    # Version 2: the note changes, the decided values do not. A structured
    # edit, so it claims nothing.
    data["controls"][0]["note"] = "Reworded."
    r = _apply(admin_client, data, decisions=[])
    assert r.status_code == 201 and r.json()["version_created"] is True, r.text
    assert r.json()["decided"] == {"bulk_accepted": 1}
    (v2,) = _rows(db_session, "prov-fwd")
    assert v2.id != v1.id, "fixture must write a new version, or this test proves nothing"
    assert (v2.decided_how, v2.decided_by, v2.decided_at, v2.recommendation_id,
            v2.accepted_citations) == first

    # The same through a yaml file with no decisions field at all.
    data["controls"][0]["note"] = "Reworded again."
    r = _apply(admin_client, data)
    assert r.status_code == 201 and r.json()["version_created"] is True, r.text
    (v3,) = _rows(db_session, "prov-fwd")
    assert v3.decided_how == "bulk_accepted" and v3.decided_at == first[2]

    # Version 4: a person changes the coverage basis. Nothing carries.
    data["controls"][0]["coverage_basis"] = "platform_only"
    r = _apply(admin_client, data, decisions=[])
    assert r.status_code == 201, r.text
    (v4,) = _rows(db_session, "prov-fwd")
    assert v4.decided_how == "chosen_by_person"
    assert v4.decided_by == fake_msp_admin.id and v4.decided_at != first[2]
    assert v4.recommendation_id is None and v4.accepted_citations is None

    # The earlier versions' rows are as they were written.
    db_session.expire_all()
    assert db_session.get(BaselineControl, v1.id).decided_how == "bulk_accepted"


@pytest.mark.integration
def test_a_row_from_before_provenance_stays_unrecorded_when_copied_forward(
    admin_client, db_session
):
    """Today's apply does not write yesterday's record: a row nobody
    recorded anything about is not given a decided_how by a later version
    that leaves its values alone."""
    seed = _seed_framework_and_control(db_session)
    _existing_product(admin_client, db_session, seed, key="prov-old")
    (v1,) = _rows(db_session, "prov-old")
    db_session.execute(
        text(
            "UPDATE baseline_control SET decided_how = NULL, decided_by = NULL, "
            "decided_at = NULL WHERE id = :id"
        ),
        {"id": v1.id},
    )
    db_session.flush()
    data = yaml.safe_load(_valid_yaml("prov-old", seed["ctrl"].control_id))
    data["controls"][0]["note"] = "A new note."
    r = _apply(admin_client, data, decisions=[])
    assert r.status_code == 201 and r.json()["version_created"] is True, r.text
    assert r.json()["decided"] == {"not_recorded": 1}
    (v2,) = _rows(db_session, "prov-old")
    assert v2.id != v1.id and v2.decided_how is None and v2.decided_at is None


def _tenant_snapshot(db_session, assessment_id) -> dict:
    db_session.expire_all()
    return {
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
    }


@pytest.mark.integration
def test_an_apply_with_decisions_changes_no_control_state_history_or_score(
    admin_client, db_session, storage, fake_msp_admin
):
    """Provenance is a record. A tool a tenant has activated gets a new
    version whose row was accepted from a recommendation, and the tenant's
    control states, their history and the SPRS score are as they were."""
    seed = _seed_framework_and_control(db_session)
    cid = seed["ctrl"].control_id
    product = _existing_product(admin_client, db_session, seed, key="prov-live")
    org = Organization(id=fake_msp_admin.org_id, name=f"ProvOrg-{uuid.uuid4().hex[:6]}")
    db_session.add(org)
    db_session.flush()
    _grant(db_session, fake_msp_admin)
    assessment = start_assessment(
        db_session, org_id=org.id, framework_id=product.framework_id, name="Prov Test"
    )
    db_session.flush()
    assert admin_client.post(f"/admin/products/{product.id}/publish").status_code == 200
    act = admin_client.post(
        f"/orgs/{org.id}/assessments/{assessment.id}/products/{product.id}/activate"
    )
    assert act.status_code == 200, act.text
    before = _tenant_snapshot(db_session, assessment.id)
    assert "pending_evidence" in {s[1] for s in before["control_state"]}, (
        "fixture must have the tool credited on this tenant, or this test proves nothing"
    )

    job = _generate(
        admin_client, db_session, storage,
        [_answer(cid, classification="customer_owns", basis=None)], key="prov-live",
    )
    r = _apply(
        admin_client, _reviewed(job), job=job,
        decisions=[{"row_index": 0, "how": "accepted_individually"}],
    )
    assert r.status_code == 201 and r.json()["version_created"] is True, r.text
    (row,) = _rows(db_session, "prov-live")
    assert (row.classification, row.decided_how) == ("customer_owns", "accepted_individually")
    assert _tenant_snapshot(db_session, assessment.id) == before


@pytest.mark.integration
def test_the_seeds_rows_are_authored_in_a_file_by_nobody(db_session):
    """`wingrc seed-baselines` calls _seed_product with no decisions: a
    reviewed file, and no session to name."""
    seed = _seed_framework_and_control(db_session)
    data = yaml.safe_load(_valid_yaml("prov-seed", seed["ctrl"].control_id))
    _seed_product(db_session, seed["fw"], {seed["ctrl"].control_id: seed["ctrl"]}, data)
    (row,) = _rows(db_session, "prov-seed")
    assert (row.decided_how, row.decided_by) == ("authored_in_file", None)
    assert row.decided_at is not None


@pytest.mark.integration
def test_a_newly_accepted_row_is_recorded_anew_even_when_its_values_did_not_change(
    admin_client, db_session, storage, fake_msp_admin
):
    """The tool's row was authored in a file. A generate recommends the
    same values and a person accepts them on the row: that is a new
    decision, so it is not the old provenance copied forward."""
    seed = _seed_framework_and_control(db_session)
    cid = seed["ctrl"].control_id
    _existing_product(admin_client, db_session, seed, key="prov-again")
    (v1,) = _rows(db_session, "prov-again")
    assert (v1.decided_how, v1.classification, v1.coverage_basis) == (
        "authored_in_file", "provider_satisfies", "customer_system",
    ), "fixture must match what the generate recommends, or this test proves nothing"
    job = _generate(admin_client, db_session, storage, [_answer(cid)], key="prov-again")
    r = _apply(
        admin_client, _reviewed(job), job=job,
        decisions=[{"row_index": 0, "how": "accepted_individually"}],
    )
    assert r.status_code == 201 and r.json()["version_created"] is True, (
        f"fixture must write a new version, or this test proves nothing: {r.text}"
    )
    (v2,) = _rows(db_session, "prov-again")
    assert v2.id != v1.id
    assert (v2.classification, v2.coverage_basis) == (v1.classification, v1.coverage_basis)
    assert v2.decided_how == "accepted_individually"
    assert v2.recommendation_id == _record(db_session, job["id"]).id
    assert v2.accepted_citations
