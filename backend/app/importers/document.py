"""Document-ingestion importer: PDF/DOCX vendor CRM or baseline → candidate BaselineEntry.

Pipeline:
  1. Extract text from each source document (PDF or DOCX).
  2. Build a prompt and send to the configured AI provider.
  3. Parse the JSON response into domain types.
  4. Apply evidence-minimization rules as a hard post-AI enforcement step
     (not just a prompt instruction — the code enforces the invariants so a
     confused model can't accidentally credit a disclaimed control).
  5. Compute and attach the summary roll-up.
  6. Return the candidate BaselineEntry for engineer review.

Nothing is written anywhere — the caller decides what to do with the candidate.

Since Tool Import T.2 (2026-12-29) the same call also returns, per entry, a
recommendation for the reviewer: a coverage basis, the reasoning, and the
passages it relied on (docs/PLAN-tool-import.md, section 5.3). They come back
beside the entry (`DocumentIngest.recommendations`), never in it: **a
recommended coverage basis is not written into the row**, whose
`coverage_basis` stays unset for a person to answer. A quote is only a claim
until `recommendation_check.verify_citations` finds it in the document it
names; the prompt's rules for a quote exist because that check fails a quote
with anything added to it, by design (that module's docstring). Tests:
`test_a_recommended_coverage_basis_never_reaches_the_row` and the rest of
`tests/test_document_recommendations.py`.

When two documents are supplied (typical: an MSP baseline + the vendor CRM),
the prompt instructs the model to cross-reference them: the baseline resolves
which product is authoritative per control family; the CRM resolves the
per-objective responsibility split. This is the pattern that catches the IA
family correctly — the CRM says "customer IdP owns all of IA", and the baseline
doesn't claim it for this product, so every IA control is customer_owns.

Known gap: no OCR. A PDF that is scanned page images with no text layer is
detected (see _MIN_EXTRACTED_TEXT_CHARS below) and reported with a specific
DocumentIngestError naming the file -- it is never silently sent to the AI
provider as an empty document. Building OCR support is out of scope here;
the workaround today is a text-based re-export, or entering that product's
coverage by hand.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..ai.base import AIProvider
from ..baseline import (
    BaselineEntry,
    Classification,
    ControlEntry,
    EvidenceSpec,
    ProductMeta,
)
from ..recommendation_check import Citation, RawRecommendation

# ~4 chars/token is a conservative rule of thumb for English prose and table
# text. This caps combined input at roughly 150k tokens, leaving headroom
# under a 200k-token context window for the system prompt and the model's
# own reasoning -- comfortably above any CRM/baseline pair seen so far, but
# a real backstop against an oversized upload silently truncating context
# rather than failing with a clear message.
_MAX_INPUT_CHARS = 600_000

# Output cap for the document call. Planned per row, every row its own
# entry: with the recommendation fields an entry cost 460 to 539 output
# tokens on two real CRMs, and the model's batching moved one CRM from 21
# entries to 30 between runs (docs/roadmap.md, "T.2's first bench step,
# measured"). At about 500 tokens a row this holds about 64 rows. The
# 16,384 it replaces held about 32, and Datto RMM alone has 30, so the
# raise is required, not headroom. A response that reaches the cap is
# refused as cut off (connectors/ai.py), never parsed.
#
# The call's time limit is derived from this number: 32,768 tokens at an
# assumed worst 45 a second is 729 s, so 750 s (generate_jobs.py,
# DOCUMENT_CALL_TIMEOUT, has the arithmetic). Raising this without
# raising that makes a cap no answer can reach, and a test fails.
_INGEST_MAX_TOKENS = 32768

# A model that returns hundreds of citations for one entry is not citing.
_MAX_CITATIONS_PER_ENTRY = 12
_COVERAGE_BASES = ("customer_system", "platform_only")

# Below this many characters of extracted text, treat a document as
# effectively empty rather than send it to the AI provider. Deliberately
# low -- this exists to catch "genuinely nothing came out" (a scanned-
# image PDF with no text layer extracts to 0 characters, occasionally a
# handful from incidental header/footer artifacts), not to enforce a
# content-quality or minimum-length bar on legitimately short documents.
# A real, useful one-page product blurb easily clears this; a scanned
# page never does. OCR is out of scope -- this only detects and reports.
_MIN_EXTRACTED_TEXT_CHARS = 50


class DocumentIngestError(Exception):
    """Raised for any expected failure in the ingestion pipeline -- an
    oversized document, an unconfigured AI provider, or a response that
    doesn't parse as the expected JSON shape. Callers (the admin-upload
    router) should catch this specifically and surface it as a clear 4xx,
    never a raw 500.
    """

# ---------------------------------------------------------------------------
# Classification prompt
# ---------------------------------------------------------------------------

_SYSTEM_PROMPT = """\
You are a CMMC compliance analyst. Your task: read the vendor document(s) \
provided and extract baseline library entries in JSON.

For each CMMC / NIST 800-171 control mentioned, determine the responsibility \
split and assign one classification:

  provider_satisfies  – the vendor/product materially satisfies this control \
for in-scope assets when correctly configured.
  shared              – the product enables this control but the customer must \
configure or operate part of it.
  customer_owns       – the document explicitly says the CUSTOMER (not the \
product) is responsible. DO NOT credit the vendor. Route this control to the \
product that actually owns it.

Evidence-minimization rules — apply these in your output:
  • Only provider_satisfies and shared controls get evidence entries. \
customer_owns controls must have evidence set to [].
  • Where a single artifact satisfies multiple objectives, list it once.
  • Prefer one authoritative export or config dump over multiple screenshots.
  • Evidence type is one of: screenshot | export | document | link.

Batch an entire control family into one entry (with "control" as a list) when \
the document disclaims the whole family in a single statement \
(e.g. "the customer's IdP is responsible for all IA controls").

Recommendation fields — return these three for every entry in "controls". \
They are a recommendation to a human reviewer, who decides.

  "coverage_basis": where the product's part of this control happens. One of:
      "customer_system" – on the customer's own systems (their endpoints, \
servers, network, accounts);
      "platform_only"   – only on the vendor's own platform, portal or \
infrastructure.
    Use null when the classification is customer_owns.
  "reasoning": one or two sentences saying why you chose this classification \
and this coverage_basis.
  "citations": the passages you relied on. Each is an object:
      {"source": "<the document's name, exactly as written after '=== Source:'>",
       "quote": "<a passage from that document; see the rules below>",
       "label": "customer_systems" or "vendor_platform"}
    "label" says what the quoted passage describes: the customer's systems, \
or the vendor's own platform.

Rules for "quote". A program searches the named document for every quote. A \
quote it cannot find is shown to the reviewer as unverified and counts as no \
citation at all, so follow these exactly:
  • Copy the passage character for character from the document. Do not \
paraphrase it, correct it, summarise it or re-order it.
  • Put nothing of your own inside a quote: no note, no label, no control or \
objective identifier, and no brackets or parentheses that the document does \
not have at that point. In particular, never mark which objective a passage \
belongs to by writing something like [AC.L2-3.1.8[a]] inside the quote. If \
those characters are not in the document at that place, they must not be in \
the quote. Say which objective a passage supports in "reasoning" instead.
  • To leave out the middle of a passage, write ... in its place and nothing \
else. The text on each side of the ... must be at least 20 characters, and the \
two sides must be close together in the document (the same paragraph or table \
row).
  • Never join passages from different places into one quote. Give each its \
own citation.
  • A quote is at least 20 characters and at most a few sentences.
  • Never invent a quote. If no passage in the documents supports an entry, \
return "citations": [] for it. The reviewer is then told no source was found, \
which is the right outcome.

Return ONLY a JSON object — no markdown fences, no prose, just JSON:

{
  "product": {
    "name": "...",
    "provider": "...",
    "role": "one-sentence description of what this product does in the stack",
    "assumed_config": ["config assumption 1", "..."],
    "source_docs": ["document filename or title"]
  },
  "controls": [
    {
      "control": "AC.L2-3.1.1",
      "objectives": ["a", "b"],
      "classification": "shared",
      "coverage_basis": "customer_system",
      "reasoning": "The agent enforces this on enrolled endpoints; the \
customer assigns the roles.",
      "citations": [
        {"source": "Vendor-CRM.pdf",
         "quote": "a passage copied character for character from that document",
         "label": "customer_systems"}
      ],
      "provider_contribution": "What the product provides for this control.",
      "customer_action": "What the customer must do.",
      "evidence": [
        {"artifact": "Portal user/role list", "type": "export", "kb": "KB article"}
      ],
      "note": "optional note",
      "scope_note": "optional scope clarification"
    },
    {
      "control": ["IA.L2-3.5.1", "IA.L2-3.5.2"],
      "objectives": [],
      "classification": "customer_owns",
      "coverage_basis": null,
      "reasoning": "The document assigns identification and authentication \
to the customer's identity provider.",
      "citations": [
        {"source": "Vendor-CRM.pdf",
         "quote": "another passage copied character for character",
         "label": "customer_systems"}
      ],
      "evidence": [],
      "note": "Reason the product disclaims these controls."
    }
  ]
}

Do not invent controls not mentioned in the documents. Do not credit the vendor \
for controls it explicitly disclaims or defers to the customer.\
"""


# ---------------------------------------------------------------------------
# Text extraction
# ---------------------------------------------------------------------------


def extract_text(path: str | Path) -> str:
    """Extract plain text from a PDF or DOCX file."""
    p = Path(path)
    suffix = p.suffix.lower()
    if suffix == ".pdf":
        return _extract_pdf(p)
    if suffix in (".docx", ".doc"):
        return _extract_docx(p)
    raise ValueError(
        f"Unsupported document type: {suffix!r}. Supported: .pdf, .docx"
    )


def _extract_pdf(path: Path) -> str:
    try:
        from pypdf import PdfReader
        from pypdf.errors import PdfReadError, PyPdfError
    except ImportError as exc:
        raise RuntimeError(
            "pypdf not installed. Run: pip install 'wingrc-backend[ai]'"
        ) from exc

    try:
        reader = PdfReader(path)
    except PdfReadError as exc:
        # Covers EmptyFileError and PdfStreamError (a truncated download,
        # a corrupted upload, or bytes that just aren't a real PDF despite
        # passing the router's %PDF-header magic-byte check) -- confirmed
        # against real truncated/empty/garbage fixtures, not guessed.
        raise DocumentIngestError(
            f"{path.name}: could not read this PDF ({exc}). It may be "
            "corrupt or truncated -- try re-exporting or re-downloading "
            "it, or re-saving it from the source application."
        ) from exc

    # PdfReader opens an encrypted PDF successfully (is_encrypted=True)
    # without raising -- the failure only happens later, the first time
    # page content is actually read (FileNotDecryptedError, a PdfReadError
    # subclass). Checking here catches it before that point, with a
    # message that names the actual problem (a password) rather than a
    # generic read failure.
    if reader.is_encrypted:
        raise DocumentIngestError(
            f"{path.name} is password-protected. Remove the password (or "
            "export/print an unprotected copy) before uploading -- "
            "WinGRC has no way to supply one during ingestion."
        )

    pages = []
    try:
        for page in reader.pages:
            text = page.extract_text()
            if text:
                pages.append(text)
    except PyPdfError as exc:
        # Defense in depth: the xref/header parsed fine (PdfReader()
        # above succeeded) but a specific page's content stream is
        # corrupt -- a narrower failure than the whole-file case above,
        # still not something a reviewer can act on from a bare traceback.
        raise DocumentIngestError(
            f"{path.name}: failed while reading its pages ({exc}). The "
            "file may be corrupt."
        ) from exc
    return "\n".join(pages)


# Legacy .doc (OLE2/Compound File Binary Format) magic bytes -- python-docx
# only reads the modern zip-based .docx format, so a real .doc (or a .docx
# extension slapped on one) fails as a zip error with no hint of why. This
# check exists to give that specific, common case ("I renamed a .doc") a
# direct message instead of a generic "not a valid zip" one.
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def _extract_docx(path: Path) -> str:
    try:
        from docx import Document
    except ImportError as exc:
        raise RuntimeError(
            "python-docx not installed. Run: pip install 'wingrc-backend[ai]'"
        ) from exc
    import zipfile

    with open(path, "rb") as f:
        head = f.read(8)
    if head == _OLE2_MAGIC:
        raise DocumentIngestError(
            f"{path.name} looks like a legacy Word 97-2003 .doc file, not "
            "a modern .docx -- python-docx can only read .docx. Re-save "
            "it as .docx from Word, or export it as a PDF, before "
            "uploading."
        )

    try:
        doc = Document(path)
    except zipfile.BadZipFile as exc:
        raise DocumentIngestError(
            f"{path.name}: not a valid .docx file ({exc}). It may be "
            "corrupt, or may not actually be a Word document despite its "
            "extension."
        ) from exc
    except KeyError as exc:
        # A real zip archive, but missing the parts a .docx package must
        # have (e.g. [Content_Types].xml) -- confirmed live against a
        # plain zip file, which python-docx rejects this way rather than
        # with BadZipFile.
        raise DocumentIngestError(
            f"{path.name}: this is a zip archive but not a valid Word "
            f"document ({exc}). It may be corrupt."
        ) from exc

    parts: list[str] = []
    for para in doc.paragraphs:
        if para.text.strip():
            parts.append(para.text)
    # CRMs are often tables — extract those too.
    for table in doc.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells if c.text.strip()]
            if cells:
                parts.append(" | ".join(cells))
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# AI response parsing
# ---------------------------------------------------------------------------


def _strip_fences(text: str) -> str:
    """Remove markdown code fences a model may add despite instructions."""
    cleaned = re.sub(r"^```(?:json)?\s*", "", text.strip(), flags=re.MULTILINE)
    return re.sub(r"```\s*$", "", cleaned, flags=re.MULTILINE).strip()


def _parse_ai_json(raw: str) -> dict[str, Any]:
    cleaned = _strip_fences(raw)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError as exc:
        # The most common real-world cause is truncation: the model hit
        # max_tokens mid-object. Say so rather than surfacing a bare
        # "Expecting ',' delimiter" a reviewer can't act on.
        looks_truncated = not cleaned.rstrip().endswith("}")
        hint = (
            " The response looks truncated -- consider whether the source "
            "documents are unusually large or dense; the model may have "
            "run out of output budget mid-response."
            if looks_truncated
            else ""
        )
        raise DocumentIngestError(
            f"AI provider returned a response that isn't valid JSON: {exc}.{hint}"
        ) from exc


# ---------------------------------------------------------------------------
# Evidence-minimization enforcement
# ---------------------------------------------------------------------------


def _apply_evidence_minimization(entry: ControlEntry) -> ControlEntry:
    """Hard-enforce minimization rules regardless of what the AI produced.

    This is the code-level guarantee that customer_owns controls never carry
    evidence specs — even if the model ignores the prompt instruction.
    """
    if entry.classification == Classification.CUSTOMER_OWNS:
        return ControlEntry(
            control=entry.control,
            classification=entry.classification,
            objectives=entry.objectives,
            provider_contribution=None,
            customer_action=None,
            evidence=[],
            note=entry.note,
            scope_note=entry.scope_note,
            coverage_basis=entry.coverage_basis,
            source=entry.source,
        )
    return ControlEntry(
        control=entry.control,
        classification=entry.classification,
        objectives=entry.objectives,
        provider_contribution=entry.provider_contribution,
        customer_action=entry.customer_action,
        evidence=entry.evidence,
        note=entry.note,
        scope_note=entry.scope_note,
        coverage_basis=entry.coverage_basis,
        source=entry.source,
    )


def _parse_control(raw: dict[str, Any]) -> ControlEntry:
    cls = Classification(raw["classification"])
    evidence = [
        EvidenceSpec(
            artifact=ev["artifact"],
            type=ev["type"],
            kb=ev.get("kb"),
        )
        for ev in raw.get("evidence", [])
    ]
    entry = ControlEntry(
        control=raw["control"],
        classification=cls,
        objectives=[str(o) for o in raw.get("objectives", [])],
        provider_contribution=raw.get("provider_contribution"),
        customer_action=raw.get("customer_action"),
        evidence=evidence,
        note=raw.get("note"),
        scope_note=raw.get("scope_note"),
    )
    return _apply_evidence_minimization(entry)


def _parse_recommendation(raw: dict[str, Any]) -> RawRecommendation:
    """The recommendation fields of one entry, as the model returned them.
    Lenient where `_parse_control` is strict: a malformed citation is
    dropped and a coverage basis that is not one of the two values is None,
    because a bad recommendation is a row with less to go on, not a failed
    generate. Nothing here is checked against a document yet."""
    basis = raw.get("coverage_basis")
    if basis not in _COVERAGE_BASES or raw.get("classification") == "customer_owns":
        basis = None
    reasoning = raw.get("reasoning")
    citations = []
    listed = raw.get("citations")
    for c in listed if isinstance(listed, list) else []:
        if not isinstance(c, dict):
            continue
        source, quote, label = c.get("source"), c.get("quote"), c.get("label")
        if not isinstance(source, str) or not isinstance(quote, str):
            continue
        citations.append(Citation(source, quote, label if isinstance(label, str) else None))
    return RawRecommendation(
        coverage_basis=basis,
        reasoning=reasoning.strip() if isinstance(reasoning, str) and reasoning.strip() else None,
        citations=tuple(citations[:_MAX_CITATIONS_PER_ENTRY]),
    )


@dataclass(frozen=True)
class DocumentIngest:
    """What one document call returned. `recommendations[i]` belongs to
    `entry.controls[i]`. `sources` is each document's name and extracted
    text, the text a citation naming it is checked against."""

    entry: BaselineEntry
    recommendations: tuple[RawRecommendation, ...]
    sources: tuple[tuple[str, str], ...]


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def read_document_texts(*paths: str | Path) -> list[tuple[str, str]]:
    """Each document's name and extracted text, refusing one that yields
    almost nothing, and all of them if together they are over the limit.
    Free (no model call), so the generate route runs it before queueing a
    job (generate_jobs.py): a document that cannot be read is refused at
    once, not as a job that fails later."""
    texts: list[tuple[str, str]] = []
    for path in paths:
        p = Path(path)
        text = extract_text(p)
        stripped_len = len(text.strip())
        if stripped_len < _MIN_EXTRACTED_TEXT_CHARS:
            # A "successful" extraction that yields almost nothing is
            # worse than a clean failure: it would silently hand the AI
            # provider an empty document and present whatever it
            # hallucinates back as a real mapping. Most common real cause:
            # the PDF is scanned page images with no text layer -- OCR is
            # not implemented (see this module's own scope note), so this
            # is detected and reported, not worked around.
            raise DocumentIngestError(
                f"{p.name}: extracted only {stripped_len} character(s) of "
                "text. This usually means the PDF is scanned page images "
                "with no text layer (WinGRC does not OCR documents) or "
                "the file is otherwise empty. Upload a text-based export "
                "of this document, or enter its coverage by hand."
            )
        texts.append((p.name, text))

    combined_len = len(_combine(texts))
    if combined_len > _MAX_INPUT_CHARS:
        raise DocumentIngestError(
            f"Combined document text ({combined_len:,} characters) exceeds the "
            f"{_MAX_INPUT_CHARS:,}-character ingestion limit. Split the upload "
            "into smaller documents or trim to the sections that describe "
            "control coverage."
        )
    return texts


def _combine(texts: list[tuple[str, str]]) -> str:
    return "\n\n".join(f"=== Source: {name} ===\n{text}" for name, text in texts)


def read_documents(*paths: str | Path) -> tuple[str, list[str]]:
    """The combined text as the model is given it, and the file names."""
    texts = read_document_texts(*paths)
    return _combine(texts), [name for name, _text in texts]


def _timeout_kw(timeout: float | None) -> dict[str, float]:
    """Pass a timeout only when one is set, so a provider written before
    the argument existed still works for the request paths."""
    return {} if timeout is None else {"timeout": timeout}


def ingest_document(
    *paths: str | Path,
    product_key: str,
    ai_provider: AIProvider,
    category: str = "ESP",
    asset_type: str = "SPA",
    framework: str = "NIST 800-171 Rev 2 / CMMC L2",
    timeout: float | None = None,
) -> BaselineEntry:
    """The candidate entry alone (`ingest_document_with_recommendations`
    makes the call; this drops what it returned beside the entry)."""
    return ingest_document_with_recommendations(
        *paths,
        product_key=product_key,
        ai_provider=ai_provider,
        category=category,
        asset_type=asset_type,
        framework=framework,
        timeout=timeout,
    ).entry


def ingest_document_with_recommendations(
    *paths: str | Path,
    product_key: str,
    ai_provider: AIProvider,
    category: str = "ESP",
    asset_type: str = "SPA",
    framework: str = "NIST 800-171 Rev 2 / CMMC L2",
    timeout: float | None = None,
) -> DocumentIngest:
    """Extract candidate baseline entries from one or more vendor documents.

    Pass two documents when both a CRM and an MSP baseline are available.
    The AI cross-references them: the baseline resolves which product is
    authoritative per control family; the CRM resolves the per-objective
    responsibility split.

    Args:
        *paths:       One or more PDF or DOCX files (CRM, baseline doc, …).
        product_key:  Baseline library slug, e.g. "rocketcyber". Not inferred
                      from the doc — the author assigns this identifier.
        ai_provider:  The configured AIProvider instance.
        category:     CMMC asset category (default "ESP").
        asset_type:   CMMC asset type (default "SPA").
        framework:    Framework version string.

    Returns:
        The candidate BaselineEntry with summary computed, each entry's
        recommendation as the model returned it, and each document's text.
        Nothing is persisted.
    """
    texts = read_document_texts(*paths)
    combined, source_docs = _combine(texts), [name for name, _text in texts]

    if len(paths) > 1:
        user_msg = (
            "Two documents are provided. Cross-reference them: the baseline "
            "resolves which product is authoritative per control family; the "
            "CRM resolves the per-objective responsibility split.\n\n"
            + combined
        )
    else:
        user_msg = combined

    try:
        raw_json = ai_provider.complete(
            _SYSTEM_PROMPT, user_msg, max_tokens=_INGEST_MAX_TOKENS, **_timeout_kw(timeout)
        )
    except DocumentIngestError:
        raise
    except RuntimeError as exc:
        # NullProvider (ai_provider="none") and provider-init failures raise
        # a plain RuntimeError -- normalize to DocumentIngestError so callers
        # only need to catch one exception type from this pipeline.
        raise DocumentIngestError(str(exc)) from exc

    data = _parse_ai_json(raw_json)

    try:
        p_data = data["product"]
        product = ProductMeta(
            key=product_key,
            name=p_data.get("name", product_key),
            provider=p_data.get("provider", ""),
            category=category,
            asset_type=asset_type,
            framework=framework,
            role=p_data.get("role", "").strip(),
            assumed_config=list(p_data.get("assumed_config", [])),
            source_docs=source_docs,
        )
        raw_controls = list(data.get("controls", []))
        controls = [_parse_control(c) for c in raw_controls]
        recommendations = tuple(_parse_recommendation(c) for c in raw_controls)
    except (KeyError, TypeError, ValueError) as exc:
        raise DocumentIngestError(
            f"AI provider's JSON did not match the expected shape: {exc}"
        ) from exc

    entry = BaselineEntry(product=product, controls=controls)
    entry.summary = entry.compute_summary()
    return DocumentIngest(entry=entry, recommendations=recommendations, sources=tuple(texts))
