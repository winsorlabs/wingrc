"""Tool Import T.2's two checks that make a recommendation worth reading:
whether each citation's quote is really in its source, and which of the
enumerated reasons hold a row's classification back from bulk accept
(docs/PLAN-tool-import.md, sections 5.3 and 5.4).

The reasons are a reading aid, and are not meant to be what makes bulk
accept safe (Jarrod, 2026-12-30). On real documents they mark few rows.
The guard is structural and is T.3's to enforce: no coverage basis and
no `provider_satisfies` is bulk-accepted, whatever `held_back` returns.

Pure functions over plain values: no database, no model, no clock. The
model's part is fields on the document call (importers/document.py, whose
prompt says what a quote must be), and `recommendations.py` calls these
from the worker's generate and keeps the result as the
`baseline_recommendation` record.

**A citation is verified only when the code finds its quote in the text
of the source it names.** The model's say-so is never enough. A quote
that is not found, names a source the run did not read, is empty, or is
too short to mean anything is *unverified*. An unverified citation counts
as no source: `held_back` reads only verified citations, so a row whose
citations are all unverified gets H2. Tests:
`test_a_fabricated_quote_is_unverified_and_the_row_is_held_back_h2`, and
the rest of `tests/test_recommendation_check.py`.

**What is normalised, on both sides, before the search** (`normalise`).
Each step is there because extracted text, PDF text especially, differs
from what a model types for the same passage. Each is chosen so that a
miss leaves a quote unverified, the safe direction, and none can make an
absent passage present:
- Unicode NFKC: ligatures out of a PDF (the "fi" in one glyph),
  non-breaking and full-width spaces, and the one-glyph ellipsis become
  their plain forms.
- Case, by `casefold`.
- Quotation marks and apostrophes, straight or curly, single or double,
  are removed. A model writes `customer's` where the PDF has a curly
  apostrophe, or wraps a term in quotes the source did not.
- Dashes and hyphens of every width become `-`.
- Soft hyphens and zero-width characters are removed.
- Every run of whitespace, line breaks included, becomes one space. A
  PDF breaks lines mid-sentence; a model does not.
- Each fragment's leading and trailing punctuation is dropped, so a
  quote ending in `.` matches a sentence that continues with `,`.

**The principle that decides what may be normalised:**

    Normalise what the document's extraction did to the text. Never
    normalise what the model added to it.

A line-break hyphen is an extraction artifact: the document says
`agent-equipped`, its PDF text says `agent- equipped`, and a matcher
that misses it is failing to see what is there. A note the model wrote
inside a quote (`... this objective. [AC.L2-3.1.8[a]] CUSTOMER is ...`)
is content the model added. Allowing it as a gap would let a quote carry
`[KASEYA fully satisfies this]` in its middle and still verify, which is
the failure this check exists to prevent. So such a quote is `not_found`,
its row is held back (H2 when it has no other verified citation), and
that is the right outcome. The prompt asks for quotes with nothing
added; the check fails the ones that slip through. Test:
`test_a_note_the_model_added_inside_a_quote_is_never_treated_as_a_gap`.

**A second pass for line-break hyphens, recorded as such** (2026-12-29).
A quote is compared strictly first, as above. Only when that fails is it
compared again with every hyphen, and any whitespace after it, dropped
from both sides. That finds `agent- equipped` for `agent-equipped` and
`encryp- tion` for `encryption`. Its cost is that two passages differing
only by a hyphen (`re-sign`, `resign`) compare equal. That is accepted,
and it is why **the looser result is never indistinguishable from the
strict one**: a verified citation says which pass found it
(`matched_by`, `STRICT` or `HYPHENS_DROPPED`). The second pass changes
hyphens and the whitespace after them and nothing else, so it cannot
find a passage whose letters, digits or other punctuation differ. Tests:
`test_the_strict_pass_is_tried_first_and_the_pass_is_recorded`,
`test_the_second_pass_finds_only_what_differs_by_a_hyphen`.

It was added after a measurement, not a test: on a real CRM (Datto RMM)
the check reported 24 of 64 citations unverified on one run and 6 of 76
on the next, and every one of those 30 quotes was in the document
(docs/roadmap.md, the Tool Import entry). It was noticed because the
number looked wrong beside another document's.

**Not normalised, so it comes back unverified:** a quote the model
paraphrased. A paraphrase is not a quote.

**An ellipsis in a quote** (`...`, or the one-glyph form) splits it into
fragments. Each must be found, in order, no more than
`MAX_ELISION_GAP` characters after the one before, and each must be at
least `MIN_FRAGMENT_CHARS` long. The gap bound stops a quote stitched
from passages pages apart. The length floor stops a fragment like
`does` from matching anywhere and gluing two real passages into a claim
neither makes.

**The model's label on a citation is a claim, not a fact.** Each citation
carries the model's label for what the passage describes: the customer's
systems or the vendor's own platform (`SOURCE_LABELS`). The code can
check that a passage exists. It cannot check what the passage is about.
So the label is kept as `claimed_label`, beside the verified flag and
never folded into it, and only H3 reads it. H3 is therefore a hold
raised by the model against its own recommendation: it catches a model
that contradicts itself, and nothing else. A model that mislabels a
vendor-platform passage as the customer's systems escapes H3. What stops
that row being credited in bulk is that no coverage basis is ever
bulk-accepted (section 5.4), not H3.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from .baseline_import import own_text_disagrees

# A shorter string, like a control's own name ("audit logging"), turns up
# in nearly any document on the subject and proves only that the topic is
# mentioned.
MIN_FRAGMENT_CHARS = 20
MAX_ELISION_GAP = 300

SOURCE_LABELS = ("customer_systems", "vendor_platform")

# Which comparison verified a citation (module docstring). The second is
# looser, and a record must never show it as the first.
STRICT = "strict"
HYPHENS_DROPPED = "hyphens_dropped"

# Outcomes of checking one citation. Only "verified" counts as a source.
VERIFIED = "verified"
UNKNOWN_SOURCE = "unknown_source"
EMPTY = "empty"
TOO_SHORT = "too_short"
NOT_FOUND = "not_found"

HELD_BACK_REASONS: dict[str, str] = {
    "H1": "Research and the CRM disagree on this row. The CRM's value stands.",
    "H2": "No source found: no citation, or none whose quote was found in its source.",
    "H3": (
        "Recommended as on the customer's systems, but the model labelled every "
        "verified citation as describing the vendor's own platform."
    ),
    "H4": "The recommendation changes a value this row already has.",
    "H5": (
        "Provider satisfies, on the customer's systems, with no verified citation "
        "from the vendor's documentation."
    ),
    "H6": "The row's own text reads as a disclaim, but the recommendation credits the vendor.",
    "H8": "The row has a validation problem.",
}


@dataclass(frozen=True)
class Source:
    """One document or fetched page the run read, as extracted text.

    `vendor_documentation` is the caller's statement of who wrote it. H5
    reads it. A customer's or MSP's own document is not the vendor's. The
    generate counts every upload as the vendor's (recommendations.py says
    why, and what would reopen that).
    """

    text: str
    vendor_documentation: bool


@dataclass(frozen=True)
class Citation:
    """A citation as the model returned it, before any check."""

    source_id: str
    quote: str
    label: str | None = None


@dataclass(frozen=True)
class RawRecommendation:
    """One entry's recommendation as the model returned it, before any
    check: a claim. The recommended classification is the entry's own."""

    coverage_basis: str | None
    reasoning: str | None
    citations: tuple[Citation, ...]


@dataclass(frozen=True)
class CheckedCitation:
    source_id: str
    quote: str
    outcome: str
    # The model's label, kept as it said it. Not verified; see the module
    # docstring.
    claimed_label: str | None
    from_vendor_documentation: bool
    # STRICT or HYPHENS_DROPPED when verified, None otherwise.
    matched_by: str | None = None

    @property
    def verified(self) -> bool:
        return self.outcome == VERIFIED


_REMOVED = dict.fromkeys(
    map(
        ord,
        "'\"`\u00b4\u2018\u2019\u201a\u201b\u2032\u201c\u201d\u201e\u201f\u2033"
        "\u00ab\u00bb\u2039\u203a\u00ad\u200b\u200c\u200d\u2060\ufeff",
    ),
    None,
)
_DASHES = {ord(c): "-" for c in "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe58\ufe63\uff0d"}
_EDGE = " .,;:!?-()[]{}"
_ELLIPSIS = re.compile(r"\.{3,}")


def normalise(text: str) -> str:
    """The form both a source and a quote are compared in (module docstring)."""
    text = unicodedata.normalize("NFKC", text).casefold()
    text = text.translate(_REMOVED).translate(_DASHES)
    return re.sub(r"\s+", " ", text).strip()


def _fragments(quote: str) -> list[str]:
    parts = (p.strip(_EDGE) for p in _ELLIPSIS.split(normalise(quote)))
    return [p for p in parts if p]


_HYPHEN_AND_GAP = re.compile(r"-\s*")


def _drop_hyphens(normalised: str) -> str:
    """The second pass's form: every hyphen, and whitespace after it, gone."""
    return re.sub(r"\s+", " ", _HYPHEN_AND_GAP.sub("", normalised)).strip()


def _found_in_order(fragments: Sequence[str], text: str, start: int, first: bool) -> bool:
    if not fragments:
        return True
    head, rest = fragments[0], fragments[1:]
    at = text.find(head, start)
    while at != -1:
        if not first and at - start > MAX_ELISION_GAP:
            return False
        if _found_in_order(rest, text, at + len(head), False):
            return True
        at = text.find(head, at + 1)
    return False


def verify_citations(
    citations: Sequence[Citation], sources: Mapping[str, Source]
) -> tuple[CheckedCitation, ...]:
    """Check each citation against the text of the source it names, and
    that source only: a quote found in a different source than the one
    cited is not verified."""
    normalised = {sid: normalise(s.text) for sid, s in sources.items()}
    hyphenless: dict[str, str] = {}
    out = []
    for c in citations:
        label = c.label if c.label in SOURCE_LABELS else None
        source = sources.get(c.source_id)
        fragments = _fragments(c.quote)
        matched_by = None
        if source is None:
            outcome = UNKNOWN_SOURCE
        elif not fragments:
            outcome = EMPTY
        elif any(len(f) < MIN_FRAGMENT_CHARS for f in fragments):
            outcome = TOO_SHORT
        elif _found_in_order(fragments, normalised[c.source_id], 0, True):
            outcome, matched_by = VERIFIED, STRICT
        else:
            if c.source_id not in hyphenless:
                hyphenless[c.source_id] = _drop_hyphens(normalised[c.source_id])
            loose = [f for f in (_drop_hyphens(f) for f in fragments) if f]
            if loose and _found_in_order(loose, hyphenless[c.source_id], 0, True):
                outcome, matched_by = VERIFIED, HYPHENS_DROPPED
            else:
                outcome = NOT_FOUND
        out.append(
            CheckedCitation(
                source_id=c.source_id,
                quote=c.quote,
                outcome=outcome,
                claimed_label=label,
                from_vendor_documentation=bool(source and source.vendor_documentation),
                matched_by=matched_by,
            )
        )
    return tuple(out)


@dataclass(frozen=True)
class RowFacts:
    """What `held_back` needs to know about one row. Each field is read
    by the reason named beside it."""

    recommended_classification: str  # H4, H5, H6
    recommended_coverage_basis: str | None  # H3, H4, H5
    citations: tuple[CheckedCitation, ...]  # H2, H3, H5
    document_classification: str | None = None  # H1: the CRM's own value for this control
    research_classification: str | None = None  # H1: what web research proposed
    research_disclaim_conflict: bool = False  # H1: merge_research's flag on this control
    existing_classification: str | None = None  # H4: the current version's value
    existing_coverage_basis: str | None = None  # H4
    row_texts: tuple[str | None, ...] = ()  # H6: note, contribution, customer action, scope note
    has_validation_problem: bool = False  # H8


def held_back(row: RowFacts) -> tuple[str, ...]:
    """Every reason in `HELD_BACK_REASONS` that holds this row back, in
    the list's order. Empty means the classification may be bulk-accepted.
    A coverage basis never is, whatever this returns (section 5.4).

    H6 reads the row's own text by what a phrase means (Jarrod,
    2026-12-31; `baseline_import.own_text_disagrees`). Text saying the
    vendor does not do the thing is read on `shared` and
    `provider_satisfies` rows. Text giving the customer a duty is read on
    `provider_satisfies` rows only, because on a `shared` row that is
    what shared means: read there, "customer must" held back 2 rows of 18
    on one run of a CRM and 15 on the next. On a `shared` row H6 is a
    guard: `shared` is bulk-acceptable (T.3) and H6 stops that. On a
    `provider_satisfies` row it is a note, since that is never
    bulk-accepted. Test: `test_h6_reads_a_denial_on_every_crediting_row_
    and_a_customers_duty_on_provider_satisfies_only`."""
    verified = [c for c in row.citations if c.verified]
    cls, basis = row.recommended_classification, row.recommended_coverage_basis
    reasons = []
    if row.research_disclaim_conflict or (
        row.document_classification is not None
        and row.research_classification is not None
        and row.document_classification != row.research_classification
    ):
        reasons.append("H1")
    if not verified:
        reasons.append("H2")
    if (
        basis == "customer_system"
        and verified
        and all(c.claimed_label == "vendor_platform" for c in verified)
    ):
        reasons.append("H3")
    if (row.existing_classification is not None and row.existing_classification != cls) or (
        row.existing_coverage_basis is not None and row.existing_coverage_basis != basis
    ):
        reasons.append("H4")
    if (
        cls == "provider_satisfies"
        and basis == "customer_system"
        and not any(c.from_vendor_documentation for c in verified)
    ):
        reasons.append("H5")
    if own_text_disagrees(cls, *row.row_texts) is not None:
        reasons.append("H6")
    if row.has_validation_problem:
        reasons.append("H8")
    return tuple(reasons)
