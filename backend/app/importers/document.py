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

# ~4 chars/token is a conservative rule of thumb for English prose and table
# text. This caps combined input at roughly 150k tokens, leaving headroom
# under a 200k-token context window for the system prompt and the model's
# own reasoning -- comfortably above any CRM/baseline pair seen so far, but
# a real backstop against an oversized upload silently truncating context
# rather than failing with a clear message.
_MAX_INPUT_CHARS = 600_000

# Output cap for this call specifically -- a comprehensive CRM covering many
# controls can plausibly exceed the AIProvider default (8192, sized for
# shorter completions like practitioner-notes generation). This is a
# parameter change only; the extraction prompt itself is untouched.
_INGEST_MAX_TOKENS = 16384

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


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def read_documents(*paths: str | Path) -> tuple[str, list[str]]:
    """Extract every document's text, refusing one that yields almost
    nothing, and the combined text if it is over the limit. Returns the
    combined text and the file names. Free (no model call), so the generate
    route runs it before queueing a job (generate_jobs.py): a document that
    cannot be read is refused at once, not as a job that fails later."""
    doc_texts: list[str] = []
    source_docs: list[str] = []
    for path in paths:
        p = Path(path)
        source_docs.append(p.name)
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
        doc_texts.append(f"=== Source: {p.name} ===\n{text}")

    combined = "\n\n".join(doc_texts)
    if len(combined) > _MAX_INPUT_CHARS:
        raise DocumentIngestError(
            f"Combined document text ({len(combined):,} characters) exceeds the "
            f"{_MAX_INPUT_CHARS:,}-character ingestion limit. Split the upload "
            "into smaller documents or trim to the sections that describe "
            "control coverage."
        )
    return combined, source_docs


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
        A candidate BaselineEntry with summary computed. Nothing is persisted.
    """
    combined, source_docs = read_documents(*paths)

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
        controls = [_parse_control(c) for c in data.get("controls", [])]
    except (KeyError, TypeError, ValueError) as exc:
        raise DocumentIngestError(
            f"AI provider's JSON did not match the expected shape: {exc}"
        ) from exc

    entry = BaselineEntry(product=product, controls=controls)
    entry.summary = entry.compute_summary()
    return entry
