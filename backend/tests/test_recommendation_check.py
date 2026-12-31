"""Citation verification and the held-back list (Tool Import T.2's pure
part; app/recommendation_check.py's docstring holds the rules).

The reasons are written out here, not read from HELD_BACK_REASONS
(CLAUDE.md, "A test naming a rule's cases writes them out itself").
"""

from __future__ import annotations

import pytest

from app.recommendation_check import (
    EMPTY,
    HELD_BACK_REASONS,
    HYPHENS_DROPPED,
    MAX_ELISION_GAP,
    NOT_FOUND,
    STRICT,
    TOO_SHORT,
    UNKNOWN_SOURCE,
    VERIFIED,
    Citation,
    RowFacts,
    Source,
    held_back,
    normalise,
    verify_citations,
)

# Shaped like text out of a vendor CRM PDF: a line break mid-sentence, a
# curly apostrophe, a ligature, a non-breaking space and an en dash.
CRM_TEXT = (
    "3.5.3 Multifactor authentication\n"
    "RocketCyber\u2019s console enforces multifactor authentication for\n"
    "all administrator logins, as con\ufb01gured on the RocketCyber platform.\u00a0"
    "The customer\u2019s\n"
    "identity provider authenticates users of the customer\u2019s own systems \u2013\n"
    "RocketCyber does not manage those accounts.\n"
    "3.14.2 Malicious code protection\n"
    "The RocketCyber agent monitors endpoints for malicious activity and\n"
    "alerts the SOC within fifteen minutes of detection. Traffic is protected by encryp-\n"
    "tion in transit."
)
PAGE_TEXT = "Our managed SOC watches every agent-enrolled endpoint around the clock."

SOURCES = {
    "crm": Source(text=CRM_TEXT, vendor_documentation=True),
    "msp": Source(text="The MSP reviews SOC alerts each business day.", vendor_documentation=False),
    "web:rocketcyber.com": Source(text=PAGE_TEXT, vendor_documentation=True),
}


def _one(source_id: str, quote: str, label: str | None = None):
    (checked,) = verify_citations([Citation(source_id, quote, label)], SOURCES)
    return checked


# --- citation verification ---


def test_a_fabricated_quote_is_unverified_and_the_row_is_held_back_h2():
    """The test that shows the check exists. The quote reads like the
    CRM and names it, and is not in it."""
    real = _one("crm", "monitors endpoints for malicious activity")
    assert real.outcome == VERIFIED, "fixture must verify a real quote or this test proves nothing"

    fabricated = _one(
        "crm", "RocketCyber encrypts all customer data at rest using FIPS-validated modules"
    )
    assert fabricated.outcome == NOT_FOUND
    assert not fabricated.verified

    row = RowFacts(
        recommended_classification="provider_satisfies",
        recommended_coverage_basis="customer_system",
        citations=(fabricated,),
    )
    assert "H2" in held_back(row)


def test_a_row_with_one_real_citation_among_fabricated_ones_is_not_h2():
    checked = verify_citations(
        [
            Citation("crm", "RocketCyber encrypts all customer data at rest"),
            Citation("crm", "alerts the SOC within fifteen minutes of detection"),
        ],
        SOURCES,
    )
    assert [c.outcome for c in checked] == [NOT_FOUND, VERIFIED]
    row = RowFacts("shared", "customer_system", checked)
    assert "H2" not in held_back(row)


@pytest.mark.parametrize(
    "quote",
    [
        # line breaks, the ligature and the curly apostrophe out of the PDF
        "RocketCyber's console enforces multifactor authentication for all administrator"
        " logins, as configured",
        # case
        "ROCKETCYBER DOES NOT MANAGE THOSE ACCOUNTS",
        # curly quotes the model added around a term
        "the \u201ccustomer's\u201d identity provider authenticates users",
        # a hyphen where the PDF had an en dash, and the non-breaking space
        "the customer's own systems - RocketCyber does not manage those accounts",
        # a trailing full stop where the source carries on
        "monitors endpoints for malicious activity.",
        # an ellipsis, in both spellings
        "The RocketCyber agent monitors endpoints ... alerts the SOC within fifteen minutes",
        "The RocketCyber agent monitors endpoints \u2026 alerts the SOC within fifteen minutes",
    ],
)
def test_what_normalisation_lets_through(quote):
    assert _one("crm", quote).outcome == VERIFIED


@pytest.mark.parametrize(
    ("quote", "outcome"),
    [
        # paraphrase is not a quote
        ("RocketCyber requires MFA for every admin login to its platform", NOT_FOUND),
        # fragments out of order
        ("alerts the SOC within fifteen minutes ... The RocketCyber agent monitors", NOT_FOUND),
        # a short fragment would glue two passages into a claim neither makes
        ("RocketCyber does ... manage those accounts", TOO_SHORT),
        ("audit logging", TOO_SHORT),
        ("", EMPTY),
        (" ... ", EMPTY),
    ],
)
def test_what_normalisation_does_not_let_through(quote, outcome):
    assert _one("crm", quote).outcome == outcome


def test_the_strict_pass_is_tried_first_and_the_pass_is_recorded():
    # In the source as written: strict, though the looser pass would find it too.
    strict = _one("web:rocketcyber.com", "watches every agent-enrolled endpoint around the clock")
    assert (strict.outcome, strict.matched_by) == (VERIFIED, STRICT)
    # A word the PDF broke across a line ("encryp-\ntion"): the second pass only.
    broken = _one("crm", "Traffic is protected by encryption in transit")
    assert (broken.outcome, broken.matched_by) == (VERIFIED, HYPHENS_DROPPED)
    # A compound the PDF wrapped after its hyphen ("agent- equipped").
    wrapped = Source(
        text="directing authorized communications solely to agent-\nequipped systems.",
        vendor_documentation=True,
    )
    (c,) = verify_citations(
        [Citation("datto", "authorized communications solely to agent-equipped systems")],
        {"datto": wrapped},
    )
    assert (c.outcome, c.matched_by) == (VERIFIED, HYPHENS_DROPPED)
    # Nothing unverified claims a pass.
    for quote in ("RocketCyber requires MFA for every admin login", "audit logging", ""):
        assert _one("crm", quote).matched_by is None
    assert _one("nowhere", "Traffic is protected by encryption in transit").matched_by is None


def test_the_second_pass_finds_only_what_differs_by_a_hyphen():
    text = "The relay re-signs each agent- equipped system nightly."
    src = {"d": Source(text=text, vendor_documentation=True)}

    def check(quote):
        (c,) = verify_citations([Citation("d", quote)], src)
        return c.outcome, c.matched_by

    # The accepted collision: a hyphen is the only difference.
    assert check("The relay resigns each agent-equipped system") == (VERIFIED, HYPHENS_DROPPED)
    # A different letter, digit or word is still absent on both passes.
    assert check("The relay re-signs each agent-equipped server nightly") == (NOT_FOUND, None)
    assert check("The relay re-signs every agent-equipped system") == (NOT_FOUND, None)
    assert check("The relay re-signed each agent-equipped system") == (NOT_FOUND, None)


@pytest.mark.parametrize(
    "note",
    [
        "[AC.L2-3.1.8[a]]",
        "[KASEYA fully satisfies this]",
        "(see AC.L2-3.1.8)",
        "[repeated for all IA.L2-3.5.4 through IA.L2-3.5.11 objectives]",
    ],
)
def test_a_note_the_model_added_inside_a_quote_is_never_treated_as_a_gap(note):
    """Normalise what extraction did to the text, never what the model
    added (module docstring). Both halves are in the source, adjacent and
    in order; the note between them is the model's, so the quote fails."""
    src = {
        "d": Source(
            text=(
                "AC.L2-3.1.8[a] KASEYA holds no responsibility in meeting this objective. "
                "CUSTOMER is responsible for establishing measures to limit unsuccessful "
                "logon attempts."
            ),
            vendor_documentation=True,
        )
    }
    first = "KASEYA holds no responsibility in meeting this objective."
    second = (
        "CUSTOMER is responsible for establishing measures to limit unsuccessful "
        "logon attempts."
    )
    (plain,) = verify_citations([Citation("d", f"{first} {second}")], src)
    assert plain.verified, "fixture must verify without the note or this test proves nothing"
    for quote in (f"{first} {note} {second}", f"{first} {note}"):
        (c,) = verify_citations([Citation("d", quote)], src)
        assert (c.outcome, c.matched_by) == (NOT_FOUND, None), quote


def test_an_elided_quote_spanning_more_than_the_gap_is_unverified():
    filler = "x" * (MAX_ELISION_GAP + 1)
    sources = {"d": Source(f"the first passage is here {filler} the second passage is here", True)}
    near = {"d": Source("the first passage is here and the second passage is here", True)}
    quote = "the first passage is here ... the second passage is here"
    (ok,) = verify_citations([Citation("d", quote)], near)
    assert ok.outcome == VERIFIED, "fixture must verify the same quote with a short gap"
    (far,) = verify_citations([Citation("d", quote)], sources)
    assert far.outcome == NOT_FOUND


def test_a_quote_is_checked_against_the_source_it_names_only():
    in_msp = "The MSP reviews SOC alerts each business day"
    assert _one("msp", in_msp).outcome == VERIFIED, "fixture must find it in its real source"
    assert _one("crm", in_msp).outcome == NOT_FOUND
    assert _one("web:somewhere-else.com", in_msp).outcome == UNKNOWN_SOURCE


def test_the_label_is_kept_and_never_changes_the_outcome():
    quote = "monitors endpoints for malicious activity"
    by_label = {
        label: _one("crm", quote, label)
        for label in ("customer_systems", "vendor_platform", None, "made-up")
    }
    assert {c.outcome for c in by_label.values()} == {VERIFIED}
    assert by_label["customer_systems"].claimed_label == "customer_systems"
    assert by_label["vendor_platform"].claimed_label == "vendor_platform"
    assert by_label["made-up"].claimed_label is None
    fake = _one("crm", "RocketCyber encrypts all customer data at rest", "customer_systems")
    assert fake.outcome == NOT_FOUND and fake.claimed_label == "customer_systems"


def test_normalise_never_removes_letters_or_digits():
    # A normalisation that dropped content could make an absent passage present.
    text = "Abc 123 \u00e9t\u00e9 x-y"
    assert normalise(text) == "abc 123 \u00e9t\u00e9 x-y"


# --- the held-back list ---

CRM_QUOTE = "monitors endpoints for malicious activity"
MSP_QUOTE = "The MSP reviews SOC alerts each business day"


def _clean(**over) -> RowFacts:
    """A row that nothing holds back: verified vendor citation labelled
    the customer's systems, no disagreement, nothing existing, no
    disclaim, no problem."""
    base = dict(
        recommended_classification="provider_satisfies",
        recommended_coverage_basis="customer_system",
        citations=(_one("crm", CRM_QUOTE, "customer_systems"),),
    )
    base.update(over)
    return RowFacts(**base)


def test_the_reasons_are_h1_to_h8_without_h7():
    """H7 held back `assists` without a verified citation. The value was
    removed (migration 0081), so the reason went with it. The number is
    not reused: H8 keeps its name, which the plan and the screen use."""
    assert list(HELD_BACK_REASONS) == ["H1", "H2", "H3", "H4", "H5", "H6", "H8"]
    assert all(HELD_BACK_REASONS.values())


def test_a_clean_row_is_not_held_back():
    assert held_back(_clean()) == ()


def test_h1_research_and_the_crm_disagree():
    assert (
        held_back(_clean(document_classification="shared", research_classification="shared")) == ()
    )
    assert held_back(
        _clean(
            document_classification="customer_owns", research_classification="provider_satisfies"
        )
    ) == ("H1",)


def test_h1_includes_merge_researchs_disclaim_conflict():
    assert held_back(_clean(research_disclaim_conflict=True)) == ("H1",)


def test_h1_needs_both_sides():
    assert held_back(_clean(document_classification="shared")) == ()
    assert held_back(_clean(research_classification="shared")) == ()


def test_h2_no_citation():
    assert "H2" in held_back(
        _clean(
            recommended_classification="customer_owns",
            recommended_coverage_basis=None,
            citations=(),
        )
    )


def test_h2_only_unverified_citations():
    unverified = (
        _one("crm", "RocketCyber encrypts all customer data at rest"),
        _one("nowhere", CRM_QUOTE),
    )
    assert held_back(
        _clean(
            recommended_classification="customer_owns",
            recommended_coverage_basis=None,
            citations=unverified,
        )
    ) == ("H2",)


def test_h3_customer_system_where_every_verified_citation_is_labelled_vendor_platform():
    vendor = (_one("crm", CRM_QUOTE, "vendor_platform"),)
    assert held_back(_clean(citations=vendor)) == ("H3",)
    mixed = (
        _one("crm", CRM_QUOTE, "vendor_platform"),
        _one("crm", "alerts the SOC within fifteen minutes", "customer_systems"),
    )
    assert held_back(_clean(citations=mixed)) == ()


def test_h3_ignores_an_unverified_citation_labelled_customer_systems():
    # The fabricated one cannot rescue the row from H3: only verified ones count.
    cites = (
        _one("crm", CRM_QUOTE, "vendor_platform"),
        _one("crm", "RocketCyber encrypts all customer data at rest", "customer_systems"),
    )
    assert held_back(_clean(citations=cites)) == ("H3",)


def test_h4_the_recommendation_changes_an_existing_value():
    assert (
        held_back(
            _clean(
                existing_classification="provider_satisfies",
                existing_coverage_basis="customer_system",
            )
        )
        == ()
    )
    assert held_back(_clean(existing_classification="shared")) == ("H4",)
    assert held_back(_clean(existing_coverage_basis="platform_only")) == ("H4",)


def test_h4_filling_an_empty_value_is_not_a_change():
    assert held_back(_clean(existing_classification=None, existing_coverage_basis=None)) == ()


def test_h5_provider_satisfies_on_customer_systems_needs_a_verified_vendor_citation():
    """H5 on its own: the combination that activates coverage and writes
    provider_satisfies into the matrix."""
    msp_only = (_one("msp", MSP_QUOTE, "customer_systems"),)
    assert msp_only[0].verified, "fixture must verify the MSP quote or this test proves nothing"
    assert held_back(_clean(citations=msp_only)) == ("H5",)

    # The same citation on any other combination is not H5.
    assert "H5" not in held_back(_clean(recommended_classification="shared", citations=msp_only))
    assert "H5" not in held_back(
        _clean(recommended_coverage_basis="platform_only", citations=msp_only)
    )

    # A fabricated quote naming the vendor's CRM does not satisfy it.
    fake_vendor = (
        _one("crm", "RocketCyber encrypts all customer data at rest", "customer_systems"),
    )
    assert set(held_back(_clean(citations=fake_vendor))) == {"H2", "H5"}

    # A verified vendor citation does, from a fetched vendor page as well as the CRM.
    page = (
        _one("web:rocketcyber.com", "watches every agent-enrolled endpoint", "customer_systems"),
    )
    assert held_back(_clean(citations=page)) == ()


def test_h6_reads_a_denial_on_every_crediting_row_and_a_customers_duty_on_provider_satisfies_only():
    """A shared row giving the customer a duty is what shared means, so
    H6 is not read there. A shared row whose text says the vendor does
    not do the thing is held back: shared is bulk-acceptable, so there H6
    is the guard (held_back's docstring)."""
    texts = ("The customer is responsible for configuring alert routing.", None)
    assert held_back(_clean(row_texts=texts)) == ("H6",)
    assert held_back(_clean(recommended_classification="shared", row_texts=texts)) == ()
    denial = ("Kaseya explicitly states it does not implement or enforce this.", None)
    assert held_back(_clean(row_texts=denial)) == ("H6",)
    assert held_back(_clean(recommended_classification="shared", row_texts=denial)) == ("H6",)
    assert "H6" not in held_back(
        _clean(
            recommended_classification="customer_owns",
            recommended_coverage_basis=None,
            row_texts=denial,
        )
    )
    assert "H6" not in held_back(
        _clean(
            recommended_classification="customer_owns",
            recommended_coverage_basis=None,
            row_texts=texts,
        )
    )
    assert held_back(_clean(row_texts=("Agent installed on every endpoint.",))) == ()


def test_no_reason_is_h7_whatever_basis_a_model_names():
    """A model may still answer `assists`. Nothing special holds it back,
    because validation refuses the value (H8, from the dry run) and a
    coverage basis is never bulk-accepted anyway."""
    unverified = (_one("crm", "RocketCyber encrypts all customer data at rest"),)
    for basis in ("assists", "customer_system", "platform_only", None):
        for cites in ((), unverified):
            assert "H7" not in held_back(
                _clean(
                    recommended_classification="shared",
                    recommended_coverage_basis=basis,
                    citations=cites,
                )
            )


def test_h8_a_validation_problem():
    assert held_back(_clean(has_validation_problem=True)) == ("H8",)
