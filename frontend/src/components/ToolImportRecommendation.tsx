// The Tool Import review's recommendation column (docs/PLAN-tool-import.md
// 5.1, 5.3; slice T.2). It shows what the generate recommended and what the
// code found when it checked each quote. The cell, in the closed row, says
// the recommended answers, why a held-back one is held back and where it
// was read; the row's expansion holds the reasoning and the quotes. It
// offers no way to take a recommendation: accepting is T.3, and until then
// an answer is chosen by hand in the row's own controls.
import { CLASSIFICATION_LABELS, COVERAGE_BASIS_LABELS } from "../lib/baseline";
import {
  chosenNote,
  labelSentence,
  outcomeText,
  recommendedResponsible,
  recommendedSystems,
  sourcesLine,
  stateText,
  summarySentence,
  type Recommendation,
  type RowMatch,
} from "../lib/recommendation";

export const HELD_FILTER = "_held";

export function RecommendationSummary({
  rec,
  shown,
  heldRows,
  filter,
  onFilter,
}: {
  rec: Recommendation;
  shown: number;
  heldRows: number[];
  filter: string | null;
  onFilter: (kind: string | null) => void;
}) {
  const n = heldRows.length;
  return (
    <div className="recommendation-summary" role="status">
      {summarySentence(rec, shown, n)}
      {n > 0 && (
        <>
          {" "}
          <button
            type="button"
            className="review-banner-filter"
            aria-pressed={filter === HELD_FILTER}
            onClick={() => onFilter(filter === HELD_FILTER ? null : HELD_FILTER)}
          >
            {n} {n === 1 ? "is" : "are"} held back: the code found a reason to read {n === 1 ? "it" : "them"} closely
          </button>
          {filter === HELD_FILTER && (
            <>
              {" "}
              <button type="button" className="review-banner-filter" onClick={() => onFilter(null)}>
                Show every row
              </button>
            </>
          )}
        </>
      )}
    </div>
  );
}

export function RecommendationCell({
  match,
  classification,
  coverageBasis,
}: {
  match: RowMatch;
  classification: string | null;
  coverageBasis: string | null;
}) {
  if (match.kind === "none") {
    return <span className="field-hint">None: this row was not in the document's answer</span>;
  }
  if (match.kind === "moved") {
    return (
      <span className="field-hint">
        None shown: the recommendation was for {match.was.join(", ") || "another control"}, and this row
        now names a different one
      </span>
    );
  }
  const row = match.row;
  const held = row.held_back.length > 0;
  const whoNote = chosenNote(row.classification, classification, CLASSIFICATION_LABELS);
  const systemsNote =
    row.classification === "customer_owns" || classification === "customer_owns"
      ? null
      : chosenNote(row.coverage_basis, coverageBasis, COVERAGE_BASIS_LABELS);
  return (
    <div className="recommendation-cell">
      <div>
        <span className="recommendation-q">Who:</span> {recommendedResponsible(row)}
        {whoNote && <div className="field-hint">{whoNote}</div>}
      </div>
      <div>
        <span className="recommendation-q">Systems:</span> {recommendedSystems(row)}
        {systemsNote && <div className="field-hint">{systemsNote}</div>}
      </div>
      {held ? (
        <div className="field-disclaim-hint">
          ⚠ {stateText(row)}
          <ul className="recommendation-held">
            {row.held_back.map((h) => (
              <li key={h.code}>{h.reason}</li>
            ))}
          </ul>
        </div>
      ) : (
        <div className="field-hint">✓ {stateText(row)}</div>
      )}
      <div className="field-hint">{sourcesLine(row)}</div>
    </div>
  );
}

export function RecommendationDetail({ match }: { match: RowMatch }) {
  if (match.kind !== "ok") return null;
  const row = match.row;
  return (
    <section className="recommendation-detail" aria-label="Recommendation">
      <div className="recommendation-detail-title">
        Recommended: {recommendedResponsible(row)}; {recommendedSystems(row)}
      </div>
      {row.reasoning && <p className="recommendation-reasoning">{row.reasoning}</p>}
      {row.citations.length === 0 ? (
        <div className="field-hint">The recommendation cites nothing.</div>
      ) : (
        <ul className="recommendation-citations">
          {row.citations.map((c, i) => {
            const label = labelSentence(c.claimed_label, c.verified);
            return (
              <li key={i}>
                <blockquote>{c.quote || "(no quote)"}</blockquote>
                <div className="field-hint">From {c.source}</div>
                <div className={c.verified ? "field-hint" : "field-problem-hint"}>
                  {c.verified ? "✓ " : "✗ "}
                  {outcomeText(c.outcome)}
                </div>
                {label && <div className="field-hint">{label}</div>}
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
