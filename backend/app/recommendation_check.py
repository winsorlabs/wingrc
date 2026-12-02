"""Tool Import T.2's two checks that make a recommendation worth reading:
whether each citation's quote is really in its source, and which of the
enumerated reasons hold a row's classification back from bulk accept
(docs/PLAN-tool-import.md, sections 5.3 and 5.4).

Pure functions over plain values: no database, no model, no clock. The
route that will call them, the `baseline_recommendation` record and the
model's prompt are later work. Generating with recommendations waits for
the generate to become a background job (docs/roadmap.md, "The
with-research generate timed out at 60 s on live").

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

**Not normalised, so these come back unverified:** a word hyphenated
across a PDF line break (`encryp- tion`), and a quote the model
paraphrased. Joining hyphenated breaks would also join real compounds,
and a paraphrase is not a quote.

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

from .baseline_import import _disclaims_coverage

# A shorter string, like a control's own name ("audit logging"), turns up
# in nearly any document on the subject and proves only that the topic is
# mentioned.
MIN_FRAGMENT_CHARS = 20
MAX_ELISION_GAP = 300

SOURCE_LABELS = ("customer_systems", "vendor_platform")

# Outcomes of checking one citation. Only "verified" counts as a source.
VERIFIED = "verified"
UNKNOWN_SOURCE = "unknown_source"
EMPTY = "empty"
TOO_SHORT = "too_short"
NOT_FOUND = "not_found"

# Classifications that credit the vendor with coverage: the same pair
# build_preview's disclaim check uses.
_CREDITING = ("shared", "provider_satisfies")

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
    "H7": "Assists is recommended without a verified citation.",
    "H8": "The row has a validation problem.",
}


@dataclass(frozen=True)
class Source:
    """One document or fetched page the run read, as extracted text.

    `vendor_documentation` is the caller's statement of who wrote it. H5
    reads it. A customer's or MSP's own document is not the vendor's.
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
class CheckedCitation:
    source_id: str
    quote: str
    outcome: str
    # The model's label, kept as it said it. Not verified; see the module
    # docstring.
    claimed_label: str | None
    from_vendor_documentation: bool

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
    out = []
    for c in citations:
        label = c.label if c.label in SOURCE_LABELS else None
        source = sources.get(c.source_id)
        fragments = _fragments(c.quote)
        if source is None:
            outcome = UNKNOWN_SOURCE
        elif not fragments:
            outcome = EMPTY
        elif any(len(f) < MIN_FRAGMENT_CHARS for f in fragments):
            outcome = TOO_SHORT
        elif _found_in_order(fragments, normalised[c.source_id], 0, True):
            outcome = VERIFIED
        else:
            outcome = NOT_FOUND
        out.append(
            CheckedCitation(
                source_id=c.source_id,
                quote=c.quote,
                outcome=outcome,
                claimed_label=label,
                from_vendor_documentation=bool(source and source.vendor_documentation),
            )
        )
    return tuple(out)


@dataclass(frozen=True)
class RowFacts:
    """What `held_back` needs to know about one row. Each field is read
    by the reason named beside it."""

    recommended_classification: str  # H4, H5, H6
    recommended_coverage_basis: str | None  # H3, H4, H5, H7
    citations: tuple[CheckedCitation, ...]  # H2, H3, H5, H7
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
    A coverage basis never is, whatever this returns (section 5.4)."""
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
    if cls in _CREDITING and _disclaims_coverage(*row.row_texts):
        reasons.append("H6")
    if basis == "assists" and not verified:
        reasons.append("H7")
    if row.has_validation_problem:
        reasons.append("H8")
    return tuple(reasons)
