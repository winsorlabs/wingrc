"""Tool Import T.2, without a database: the recommendation fields on the
document call (importers/document.py), checking them against the
documents (recommendations.check) and the held-back reasons per row
(recommendations.build_rows).
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app import recommendations
from app.ai.base import AIProvider
from app.baseline import to_yaml_dict
from app.importers import document
from app.recommendation_check import Citation, RawRecommendation

CRM = (
    "Customer Responsibility Matrix. The agent records every logon on enrolled "
    "endpoints and forwards it to the console. The customer reviews the alerts "
    "the console raises. Single sign-on to the vendor portal is enforced by the "
    "vendor for its own staff."
)
BASELINE = (
    "MSP baseline. Identity is provided by the customer's identity provider for "
    "every tool in the stack, and multifactor is enforced there."
)


class _Provider(AIProvider):
    def __init__(self, answer: dict) -> None:
        self.answer = answer
        self.max_tokens: int | None = None

    def complete(self, system, user, *, max_tokens=8192, timeout=None):
        self.max_tokens = max_tokens
        self.system = system
        return json.dumps(self.answer)


def _entry(**kw) -> dict:
    base = {
        "control": "AU.L2-3.3.1",
        "objectives": ["a"],
        "classification": "shared",
        "provider_contribution": "Records logons.",
        "customer_action": "Reviews alerts.",
        "evidence": [],
    }
    return {**base, **kw}


def _ingest(controls: list[dict], texts: dict[str, str] | None = None):
    texts = texts or {"crm.pdf": CRM}
    provider = _Provider({"product": {"name": "Tool", "provider": "Acme"}, "controls": controls})
    with patch.object(document, "extract_text", side_effect=lambda p: texts[p.name]):
        got = document.ingest_document_with_recommendations(
            *texts, product_key="tool", ai_provider=provider
        )
    return got, provider


# ---------------------------------------------------------------------------
# The prompt and the call
# ---------------------------------------------------------------------------


def test_the_prompt_says_a_quote_has_nothing_added_and_names_the_bracketed_case():
    """The matcher fails a quote with a note inside it, by design, so the
    prompt is the only thing that prevents one (recommendation_check's
    docstring). One run of a real CRM wrote twenty."""
    prompt = document._SYSTEM_PROMPT
    assert "Copy the passage character for character" in prompt
    assert "Put nothing of your own inside a quote" in prompt
    assert "[AC.L2-3.1.8[a]]" in prompt
    assert 'return "citations": []' in prompt


def test_the_output_cap_is_written_out():
    """Written out, not read from the module: 32,768, about 64 rows at the
    500 tokens a row measured with recommendations."""
    assert document._INGEST_MAX_TOKENS == 32768
    _got, provider = _ingest([_entry()])
    assert provider.max_tokens == 32768


# ---------------------------------------------------------------------------
# Parsing: beside the entry, never in it
# ---------------------------------------------------------------------------


def test_the_recommendation_comes_back_beside_its_entry():
    got, _ = _ingest([
        _entry(
            coverage_basis="customer_system",
            reasoning=" The agent runs on endpoints. ",
            citations=[{
                "source": "crm.pdf",
                "quote": "The agent records every logon on enrolled endpoints",
                "label": "customer_systems",
            }],
        ),
        _entry(control="AC.L2-3.1.1", classification="customer_owns", coverage_basis=None),
    ])
    assert len(got.recommendations) == len(got.entry.controls) == 2
    assert got.recommendations[0] == RawRecommendation(
        coverage_basis="customer_system",
        reasoning="The agent runs on endpoints.",
        citations=(
            Citation(
                "crm.pdf", "The agent records every logon on enrolled endpoints", "customer_systems"
            ),
        ),
    )
    assert got.recommendations[1] == RawRecommendation(None, None, ())
    assert got.sources == (("crm.pdf", CRM),)


@pytest.mark.parametrize("recommended", ["customer_system", "platform_only"])
def test_a_recommended_coverage_basis_never_reaches_the_row(recommended):
    """The row's coverage basis is a person's to answer. A recommended one
    written into the row would be an answer nobody gave."""
    got, _ = _ingest([_entry(coverage_basis=recommended)])
    assert got.recommendations[0].coverage_basis == recommended, (
        "fixture must carry a recommended basis, or this test proves nothing"
    )
    assert got.entry.controls[0].coverage_basis is None
    assert "coverage_basis" not in to_yaml_dict(got.entry)["controls"][0]


def test_a_malformed_recommendation_is_less_to_go_on_not_a_failed_generate():
    got, _ = _ingest([
        _entry(coverage_basis="assists", reasoning=7, citations="see the CRM"),
        _entry(
            control="AU.L2-3.3.2",
            coverage_basis="platform_only",
            citations=[
                "a bare string",
                {"source": "crm.pdf"},
                {"source": 3, "quote": "The customer reviews the alerts"},
                {"source": "crm.pdf", "quote": "The customer reviews the alerts", "label": 9},
            ],
        ),
        _entry(control="AC.L2-3.1.2", classification="customer_owns",
               coverage_basis="customer_system"),
    ])
    assert got.recommendations[0] == RawRecommendation(None, None, ())
    assert got.recommendations[1].coverage_basis == "platform_only"
    assert got.recommendations[1].citations == (
        Citation("crm.pdf", "The customer reviews the alerts", None),
    )
    assert got.recommendations[2].coverage_basis is None, "moot on a customer_owns row"


def test_citations_past_the_limit_are_dropped():
    many = [{"source": "crm.pdf", "quote": f"quote number {n}"} for n in range(40)]
    got, _ = _ingest([_entry(citations=many)])
    assert len(got.recommendations[0].citations) == 12


def test_ingest_document_still_returns_the_entry_alone():
    texts = {"crm.pdf": CRM}
    provider = _Provider({"product": {"name": "T"}, "controls": [_entry(coverage_basis="x")]})
    with patch.object(document, "extract_text", side_effect=lambda p: texts[p.name]):
        entry = document.ingest_document("crm.pdf", product_key="tool", ai_provider=provider)
    assert [c.control for c in entry.controls] == ["AU.L2-3.3.1"]


# ---------------------------------------------------------------------------
# recommendations.check: each citation against the document it names
# ---------------------------------------------------------------------------


def _checked(citations, texts=None):
    texts = texts or {"crm.pdf": CRM, "baseline.pdf": BASELINE}
    rec = RawRecommendation("customer_system", "Because.", tuple(citations))
    return recommendations.check(
        [rec], list(texts.items()), {"crm.pdf": "a" * 64, "baseline.pdf": "b" * 64}
    )


def test_check_verifies_against_the_named_document_and_keeps_no_text():
    out = _checked([
        Citation("crm.pdf", "The customer reviews the alerts the console raises"),
        # In the other document, not the one named.
        Citation("crm.pdf", "multifactor is enforced there"),
        Citation("baseline.pdf", "multifactor is enforced there"),
        Citation("handbook.pdf", "The customer reviews the alerts the console raises"),
    ])
    assert [c["outcome"] for c in out["entries"][0]["citations"]] == [
        "verified", "not_found", "verified", "unknown_source",
    ]
    assert out["sources"] == [
        {"id": "crm.pdf", "kind": "document", "sha256": "a" * 64, "chars": len(CRM),
         "vendor_documentation": True},
        {"id": "baseline.pdf", "kind": "document", "sha256": "b" * 64, "chars": len(BASELINE),
         "vendor_documentation": True},
    ]
    assert CRM not in json.dumps(out) and BASELINE not in json.dumps(out)


def test_check_records_which_pass_verified_and_fails_a_note_inside_a_quote():
    out = _checked([
        Citation("crm.pdf", "Single sign-on to the vendor portal is enforced"),
        Citation("crm.pdf", "Single signon to the vendor portal is enforced"),
        Citation("crm.pdf", "The agent records every logon [AU.L2-3.3.1[a]] on enrolled endpoints"),
    ])
    got = [(c["outcome"], c["matched_by"]) for c in out["entries"][0]["citations"]]
    assert got == [("verified", "strict"), ("verified", "hyphens_dropped"), ("not_found", None)]


def test_an_uploaded_document_is_counted_as_the_vendors():
    """The screen is "Generate from vendor documents", and the upload does
    not ask (recommendations.py's docstring)."""
    out = _checked([Citation("crm.pdf", "The customer reviews the alerts the console raises")])
    citation = out["entries"][0]["citations"][0]
    assert citation["outcome"] == "verified", "fixture must verify, or this test proves nothing"
    assert citation["from_vendor_documentation"] is True
    assert [s["vendor_documentation"] for s in out["sources"]] == [True, True]


# ---------------------------------------------------------------------------
# recommendations.build_rows: the held-back reasons, from the finished preview
# ---------------------------------------------------------------------------

GOOD = Citation(
    "crm.pdf", "The agent records every logon on enrolled endpoints", "customer_systems"
)


def _rows(controls, recs, **kw):
    checked = recommendations.check(recs, [("crm.pdf", CRM)], {})
    defaults = {"existing": {}, "research": {}, "conflict_rows": (), "problem_rows": ()}
    return recommendations.build_rows(controls=controls, checked=checked, **{**defaults, **kw})


def _held(controls, recs, **kw):
    return [r["held_back"] for r in _rows(controls, recs, **kw)]


def test_a_row_carries_what_was_recommended_and_what_was_found():
    rows = _rows(
        [{"control": "AU.L2-3.3.1", "classification": "shared"}],
        [RawRecommendation("customer_system", "Runs on endpoints.", (GOOD,))],
    )
    assert rows == [{
        "row_index": 0,
        "control": ["AU.L2-3.3.1"],
        "classification": "shared",
        "coverage_basis": "customer_system",
        "reasoning": "Runs on endpoints.",
        "citations": [{
            "source_id": "crm.pdf",
            "quote": GOOD.quote,
            "outcome": "verified",
            "claimed_label": "customer_systems",
            "from_vendor_documentation": True,
            "matched_by": "strict",
        }],
        "held_back": [],
    }]


def test_h2_no_citation_or_none_found():
    fabricated = Citation("crm.pdf", "The vendor fully satisfies this control for the customer")
    assert _held(
        [{"control": "A", "classification": "shared"},
         {"control": "B", "classification": "shared"}],
        [RawRecommendation("customer_system", None, ()),
         RawRecommendation("customer_system", None, (fabricated,))],
    ) == [["H2"], ["H2"]]


def test_h5_marks_provider_satisfies_on_the_customers_systems_with_no_verified_citation():
    """An upload counts as the vendor's, so a verified citation from one
    clears H5 and a fabricated one does not."""
    fabricated = Citation("crm.pdf", "The vendor fully satisfies this control for the customer")
    ps = {"classification": "provider_satisfies"}
    assert _held(
        [{"control": c, **ps} for c in "ABCD"],
        [RawRecommendation("customer_system", None, (GOOD,)),
         RawRecommendation("customer_system", None, (fabricated,)),
         RawRecommendation("customer_system", None, ()),
         RawRecommendation("platform_only", None, (GOOD,))],
    ) == [[], ["H2", "H5"], ["H2", "H5"], []]


def test_h4_a_changed_classification_or_coverage_basis():
    controls = [
        {"control": "A", "classification": "shared"},
        {"control": "B", "classification": "shared"},
        {"control": "C", "classification": "shared"},
    ]
    recs = [RawRecommendation("customer_system", None, (GOOD,))] * 3
    existing = {
        "A": ("shared", "customer_system"),
        "B": ("customer_owns", "customer_system"),
        "C": ("shared", "platform_only"),
    }
    assert _held(controls, recs, existing=existing) == [[], ["H4"], ["H4"]]


def test_h4_does_not_read_a_coverage_basis_nobody_chose():
    """A customer_owns row carries the column's default, and a recommended
    basis of None is no recommendation. Neither is a changed value."""
    existing = {"A": ("customer_owns", "customer_system"), "B": ("shared", "platform_only")}
    assert existing["A"][1] is not None, "fixture must carry the default, or this proves nothing"
    assert _held(
        [{"control": "A", "classification": "customer_owns"},
         {"control": "B", "classification": "shared"}],
        [RawRecommendation(None, None, (GOOD,)), RawRecommendation(None, None, (GOOD,))],
        existing=existing,
    ) == [[], []]


def test_h1_research_that_disagrees_or_that_the_document_disclaims():
    controls = [
        {"control": "A", "classification": "shared"},
        {"control": "B", "classification": "shared"},
        {"control": "C", "classification": "customer_owns"},
    ]
    recs = [RawRecommendation("customer_system", None, (GOOD,))] * 3
    assert _held(
        controls, recs,
        research={"A": ["provider_satisfies"], "B": ["shared"]},
        conflict_rows={2},
    ) == [["H1"], [], ["H1"]]


def test_h6_reads_a_customers_duty_on_provider_satisfies_and_a_denial_on_shared_too():
    note = "The customer is responsible for this control."
    denial = "The vendor does not implement or enforce this control."
    assert _held(
        [{"control": "A", "classification": "provider_satisfies", "note": note},
         {"control": "B", "classification": "provider_satisfies", "customer_action": note},
         {"control": "C", "classification": "shared", "note": note},
         {"control": "D", "classification": "shared", "customer_action": note},
         {"control": "E", "classification": "shared", "note": denial},
         {"control": "F", "classification": "shared", "scope_note": denial},
         {"control": "G", "classification": "customer_owns", "note": denial}],
        [RawRecommendation("customer_system", None, (GOOD,))] * 7,
    ) == [["H6"], ["H6"], [], [], ["H6"], ["H6"], []]


def test_h8_a_row_with_something_wrong_but_not_an_unanswered_coverage_basis():
    problems = [
        SimpleNamespace(row_index=0, kind="coverage_basis_unset"),
        SimpleNamespace(row_index=1, kind="control_unknown"),
        SimpleNamespace(row_index=2, kind="objective_unknown"),
        SimpleNamespace(row_index=None, kind="product_field_required"),
    ]
    assert recommendations.h8_rows(problems) == {1, 2}
    controls = [{"control": c, "classification": "shared"} for c in "ABC"]
    recs = [RawRecommendation("customer_system", None, (GOOD,))] * 3
    assert _held(controls, recs, problem_rows=recommendations.h8_rows(problems)) == [
        [], ["H8"], ["H8"],
    ]


def test_a_batched_row_is_held_back_if_any_of_its_controls_gives_a_reason():
    assert _held(
        [{"control": ["A", "B"], "classification": "customer_owns"}],
        [RawRecommendation(None, None, (GOOD,))],
        existing={"B": ("shared", "customer_system")},
    ) == [["H4"]]


def test_reasons_come_in_the_lists_order():
    held = _held(
        [{"control": "A", "classification": "provider_satisfies"}],
        [RawRecommendation("customer_system", None, ())],
        existing={"A": ("shared", "customer_system")},
        problem_rows={0},
    )
    assert held == [["H2", "H4", "H5", "H8"]]


def test_a_row_the_document_call_did_not_return_has_no_recommendation():
    """A row web research added sits after the document call's rows."""
    rows = _rows(
        [{"control": "A", "classification": "shared"},
         {"control": "WEB", "classification": "provider_satisfies", "source": "https://x"}],
        [RawRecommendation("customer_system", None, (GOOD,))],
    )
    assert [r["control"] for r in rows] == [["A"]]


def test_a_generate_with_no_checked_recommendation_has_no_rows():
    assert recommendations.build_rows(
        controls=[{"control": "A", "classification": "shared"}], checked=None,
        existing={}, research={}, conflict_rows=(), problem_rows=(),
    ) == []


# ---------------------------------------------------------------------------
# recommendations.public: what a screen is given
# ---------------------------------------------------------------------------


def test_public_gives_each_reason_its_sentence_and_no_matching_pass():
    rows = _rows(
        [{"control": "A", "classification": "provider_satisfies",
          "note": "The customer is responsible for this control."}],
        [RawRecommendation("customer_system", "Why.", (GOOD,))],
    )
    assert rows[0]["citations"][0]["matched_by"] == "strict", (
        "the stored row must say which pass matched, or this test proves nothing"
    )
    rec = SimpleNamespace(
        id="i", generate_job_id="j", product_key="k", route="documents", model="m",
        created_at=None, applied_at=None, sources=[], rows=rows,
    )
    out = recommendations.public(rec)["rows"][0]
    assert out["citations"] == [{
        "source": "crm.pdf", "quote": GOOD.quote, "verified": True, "outcome": "verified",
        "claimed_label": "customer_systems",
    }]
    assert out["held_back"] == [{
        "code": "H6",
        "reason": "The row's own text reads as a disclaim, but the recommendation credits "
                  "the vendor.",
    }]
    assert "matched_by" not in json.dumps(recommendations.public(rec))
