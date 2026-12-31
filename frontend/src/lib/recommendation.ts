// What one generate recommended for each row (Tool Import T.2;
// backend/app/recommendations.py's `public`). Everything here is display:
// nothing in this file, or in the screen that uses it, writes a value into
// a row. Accepting is T.3 (docs/PLAN-tool-import.md, section 7).
import { CLASSIFICATION_LABELS, COVERAGE_BASIS_LABELS } from "./baseline";

export interface RecommendationCitation {
  source: string;
  quote: string;
  verified: boolean;
  outcome: string;
  claimed_label: string | null;
}

export interface HeldBackReason {
  code: string;
  reason: string;
}

export interface RecommendedRow {
  row_index: number;
  control: string[];
  classification: string;
  coverage_basis: string | null;
  reasoning: string | null;
  citations: RecommendationCitation[];
  held_back: HeldBackReason[];
}

export interface Recommendation {
  id: string;
  generate_job_id: string;
  product_key: string;
  route: string;
  model: string;
  created_at: string;
  applied_at: string | null;
  sources: { id: string; kind?: string }[];
  rows: RecommendedRow[];
}

// The outcomes recommendation_check.verify_citations can give a citation.
// Only "verified" counts as a source; the rest say why it does not.
export const OUTCOME_TEXT: Record<string, string> = {
  verified: "Found in the source it names.",
  not_found: "Unverified: this quote was not found in the source it names. It counts as no source.",
  unknown_source: "Unverified: it names a source that was not part of this generate. It counts as no source.",
  empty: "Unverified: no quote was given. It counts as no source.",
  too_short: "Unverified: the quote is too short to check. It counts as no source.",
};

export function outcomeText(outcome: string): string {
  return OUTCOME_TEXT[outcome] ?? `Unverified (${outcome}). It counts as no source.`;
}

// The model's own label for what a quoted passage describes. The code
// checks that the quote exists; nothing checks this label, so the screen
// says whose claim it is. Only a quote that was found is said to have
// been checked.
export const LABEL_TEXT: Record<string, string> = {
  customer_systems: "the customer's systems",
  vendor_platform: "the vendor's own platform",
};

export function labelSentence(label: string | null, verified: boolean): string | null {
  if (!label) return null;
  const about = LABEL_TEXT[label] ?? label;
  const claim = `The model says this passage is about ${about}. That is the model's claim`;
  return verified ? `${claim}; the code checked only that the quote is there.` : `${claim}, and nothing checked it.`;
}

export type RowMatch =
  | { kind: "none" }
  | { kind: "moved"; was: string[] }
  | { kind: "ok"; row: RecommendedRow };

function sameIds(a: string[], b: string[]): boolean {
  if (a.length !== b.length) return false;
  const want = new Set(a);
  return b.every((x) => want.has(x));
}

// A recommendation belongs to the row it was made for: same position in
// the generate's result and the same controls. A row whose controls were
// changed since is not shown someone else's recommendation.
export function matchRow(
  rec: Recommendation,
  row: { row_index: number; control: string[] }
): RowMatch {
  const found = rec.rows.find((r) => r.row_index === row.row_index);
  if (!found) return { kind: "none" };
  if (!sameIds(found.control, row.control)) return { kind: "moved", was: found.control };
  return { kind: "ok", row: found };
}

export function recommendedResponsible(row: RecommendedRow): string {
  return CLASSIFICATION_LABELS[row.classification] ?? row.classification;
}

export function recommendedSystems(row: RecommendedRow): string {
  if (row.classification === "customer_owns") return "not asked: the customer owns it";
  if (!row.coverage_basis) return "no recommendation";
  return COVERAGE_BASIS_LABELS[row.coverage_basis] ?? row.coverage_basis;
}

// Said only when the row holds an answer and it is not the recommended
// one. An unanswered question is the Needs column's to say.
export function chosenNote(
  recommended: string | null,
  chosen: string | null,
  labels: Record<string, string>
): string | null {
  if (!chosen || !recommended || chosen === recommended) return null;
  return `You chose: ${labels[chosen] ?? chosen}`;
}

export function sourcesLine(row: RecommendedRow): string {
  const ids: string[] = [];
  for (const c of row.citations) {
    if (c.verified && !ids.includes(c.source)) ids.push(c.source);
  }
  return ids.length > 0 ? `Read in: ${ids.join(", ")}` : "No source found";
}

export function stateText(row: RecommendedRow): string {
  // The reasons themselves follow in the cell, so this does not count them.
  return row.held_back.length === 0 ? "Recommended" : "Held back:";
}

// The row indexes, among the rows on screen, whose recommendation is held back.
export function heldBackRows(
  rec: Recommendation,
  rows: { row_index: number; control: string[] }[]
): number[] {
  const out: number[] = [];
  for (const row of rows) {
    const m = matchRow(rec, row);
    if (m.kind === "ok" && m.row.held_back.length > 0) out.push(row.row_index);
  }
  return out;
}

export function summarySentence(rec: Recommendation, shown: number, held: number): string {
  const rows = `${shown} row${shown === 1 ? "" : "s"}`;
  return (
    `This generate recommended an answer for ${rows} (${rec.model}). ` +
    "Nothing is filled in or accepted from a recommendation: each answer is still yours to choose."
  ) + (held === 0 ? " None is held back." : "");
}
