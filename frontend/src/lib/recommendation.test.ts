import { describe, expect, it } from "vitest";
import {
  chosenNote,
  heldBackRows,
  labelSentence,
  matchRow,
  outcomeText,
  recommendedSystems,
  sourcesLine,
  stateText,
  type Recommendation,
  type RecommendedRow,
} from "./recommendation";

function row(overrides: Partial<RecommendedRow> = {}): RecommendedRow {
  return {
    row_index: 0,
    control: ["AC.L2-3.1.1"],
    classification: "shared",
    coverage_basis: "customer_system",
    reasoning: null,
    citations: [],
    held_back: [],
    ...overrides,
  };
}

function rec(rows: RecommendedRow[]): Recommendation {
  return {
    id: "r", generate_job_id: "j", product_key: "k", route: "documents", model: "m",
    created_at: "2026-12-30T00:00:00Z", applied_at: null, sources: [], rows,
  };
}

describe("a citation's outcome, in words", () => {
  // Written out: the five outcomes recommendation_check.py can give
  // (VERIFIED, UNKNOWN_SOURCE, EMPTY, TOO_SHORT, NOT_FOUND). A sixth added
  // there without a sentence here still reads as unverified, below.
  it("says found for verified only", () => {
    expect(outcomeText("verified")).toBe("Found in the source it names.");
    for (const outcome of ["unknown_source", "empty", "too_short", "not_found"]) {
      expect(outcomeText(outcome)).toMatch(/^Unverified: /);
      expect(outcomeText(outcome)).toMatch(/It counts as no source\.$/);
    }
  });

  it("reads an outcome it does not know as unverified, never as found", () => {
    expect(outcomeText("something_new")).toBe("Unverified (something_new). It counts as no source.");
  });
});

describe("the model's label", () => {
  it("is said as the model's claim", () => {
    expect(labelSentence("vendor_platform", true)).toContain("the vendor's own platform");
    expect(labelSentence("customer_systems", true)).toContain("the customer's systems");
    expect(labelSentence("customer_systems", true)).toContain("the model's claim");
    expect(labelSentence(null, true)).toBeNull();
  });

  it("does not say the quote was checked when it was not found", () => {
    expect(labelSentence("customer_systems", true)).toContain("the code checked only that the quote is there");
    const unverified = labelSentence("customer_systems", false) ?? "";
    expect(unverified).toContain("the model's claim, and nothing checked it.");
    expect(unverified).not.toContain("the quote is there");
  });
});

describe("which recommendation belongs to a row", () => {
  const r = rec([row({ row_index: 2, control: ["AC.L2-3.1.1", "AC.L2-3.1.2"] })]);

  it("the same position and the same controls, in any order", () => {
    const m = matchRow(r, { row_index: 2, control: ["AC.L2-3.1.2", "AC.L2-3.1.1"] });
    expect(m.kind).toBe("ok");
  });

  it("not a row at another position", () => {
    expect(matchRow(r, { row_index: 0, control: ["AC.L2-3.1.1", "AC.L2-3.1.2"] }).kind).toBe("none");
  });

  it("not a row whose controls were changed, and it says what the recommendation was for", () => {
    const m = matchRow(r, { row_index: 2, control: ["AC.L2-3.1.1"] });
    expect(m).toEqual({ kind: "moved", was: ["AC.L2-3.1.1", "AC.L2-3.1.2"] });
  });
});

describe("what a cell says", () => {
  it("does not ask whose systems for a customer-owned row", () => {
    expect(recommendedSystems(row({ classification: "customer_owns", coverage_basis: null }))).toBe(
      "not asked: the customer owns it"
    );
  });

  it("says when a crediting row came with no recommended systems", () => {
    expect(recommendedSystems(row({ coverage_basis: null }))).toBe("no recommendation");
  });

  it("names only the sources of verified quotes, once each", () => {
    const cite = (source: string, verified: boolean) => ({
      source, quote: "q", verified, outcome: verified ? "verified" : "not_found", claimed_label: null,
    });
    expect(sourcesLine(row({ citations: [cite("a.pdf", true), cite("b.pdf", false), cite("a.pdf", true)] }))).toBe(
      "Read in: a.pdf"
    );
    expect(sourcesLine(row({ citations: [cite("b.pdf", false)] }))).toBe("No source found");
    expect(sourcesLine(row())).toBe("No source found");
  });

  it("counts the reasons a row is held back", () => {
    expect(stateText(row())).toBe("Recommended");
    expect(stateText(row({ held_back: [{ code: "H2", reason: "x" }] }))).toBe("Held back: 1 reason to read this row");
    expect(
      stateText(row({ held_back: [{ code: "H2", reason: "x" }, { code: "H5", reason: "y" }] }))
    ).toBe("Held back: 2 reasons to read this row");
  });

  it("notes a chosen answer only when there is one and it differs", () => {
    const labels = { shared: "Shared", customer_owns: "Customer owns" };
    expect(chosenNote("shared", "customer_owns", labels)).toBe("You chose: Customer owns");
    expect(chosenNote("shared", "shared", labels)).toBeNull();
    expect(chosenNote("shared", null, labels)).toBeNull();
    expect(chosenNote(null, "shared", labels)).toBeNull();
  });
});

describe("the held-back rows on screen", () => {
  it("leaves out a row whose controls no longer match its recommendation", () => {
    const held = [{ code: "H2", reason: "x" }];
    const r = rec([
      row({ row_index: 0, held_back: held }),
      row({ row_index: 1, control: ["AC.L2-3.1.2"], held_back: held }),
      row({ row_index: 2, control: ["AC.L2-3.1.3"] }),
    ]);
    const rows = [
      { row_index: 0, control: ["AC.L2-3.1.1"] },
      { row_index: 1, control: ["AC.L2-3.1.9"] },
      { row_index: 2, control: ["AC.L2-3.1.3"] },
    ];
    expect(heldBackRows(r, rows)).toEqual([0]);
  });
});
