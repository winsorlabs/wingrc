"""How each row of an applied mapping was decided (Tool Import T.3,
docs/PLAN-tool-import.md sections 5.5 and 5.6; migration 0083).

An apply may say, row by row, how the row's values were arrived at. This
module checks what it says against the recommendation the server holds
(recommendations.py) and gives back what to store on each
`baseline_control`. It is pure: no database, no clock.

**What a row can be recorded as** (`DECIDED_HOW`):

- `bulk_accepted`: its classification was taken from the recommendation
  with others, in one action.
- `accepted_individually`: a person took that row's recommendation on its
  own row.
- `chosen_by_person`: a person set the values; they differ from the
  recommendation, or there was none.
- `authored_in_file`: the row came from an uploaded yaml file, or from the
  seeds. Nobody claimed anything about it.
- nothing recorded (NULL): a row from before 0083; or a row applied from a
  generate, equal to its recommendation, that no claim was made about.
  The server cannot tell whether a person read such a row, so it says
  nothing rather than `chosen_by_person`. Until the wizard has an accept
  control, that is every unchanged row of a generate.

**What is refused** (`REFUSALS`, a 422 naming the row and the reason). The
server decides this from its stored run, never from what the client says
was held back:

- a `bulk_accepted` row whose recommendation the run held back, for any
  reason;
- a `bulk_accepted` row whose recommendation is `provider_satisfies`.
  Never, whatever the held-back list says (Jarrod, 2026-12-29): two runs
  of one CRM gave `provider_satisfies` and `shared` for the same control
  with every citation verified;
- an accepted row, either kind, whose classification is not the
  recommended one, or that has no recommendation;
- an `accepted_individually` row whose coverage basis is not the
  recommended one;
- an accepted row in an apply that names no generate with a record;
- a claim that is malformed, names a row that is not there, or names a
  row twice.

Test: `tests/test_baseline_provenance.py` writes each case out, one test
per held-back reason.

**A coverage basis is never bulk-accepted, and this module cannot check
that** (Jarrod, 2026-11-18). A claim has no way to say it: `how` is about
the row's classification, and a claim carrying any other field is refused.
But a client that filled coverage bases in bulk and said nothing would
look the same here as one where a person answered each. What holds the
rule is that no code path fills a coverage basis from a recommendation:
the generate leaves it unset (`tests/test_recommendations.py`) and the
screen has no control that sets more than one.

**The actor is never in a claim.** `decided_by` is the session's user,
set by the route.

**What carries forward** is `seeds/baselines._seed_product`'s part: a row
whose classification and coverage basis are unchanged from the current
version, and that is not newly accepted, keeps the provenance it had.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

DECIDED_HOW = ("bulk_accepted", "accepted_individually", "chosen_by_person", "authored_in_file")
# What an apply may claim for a row. authored_in_file is never claimed: it
# is what a file with no claims is.
CLAIMABLE = ("bulk_accepted", "accepted_individually", "chosen_by_person")
ACCEPTED = ("bulk_accepted", "accepted_individually")

_CREDITING = ("shared", "provider_satisfies")

REFUSALS: dict[str, str] = {
    "no_recommendation_record": (
        "It is marked as accepted from a recommendation, but this apply names no "
        "generate that has one."
    ),
    "no_recommendation_for_row": (
        "It is marked as accepted from a recommendation, but the generate "
        "recommended nothing for this row and these controls."
    ),
    "classification_differs": (
        "It is marked as accepted, but its classification is not the recommended one."
    ),
    "coverage_basis_differs": (
        "It is marked as accepted on its own row, but its coverage basis is not "
        "the recommended one."
    ),
    "held_back": "It is marked as accepted in bulk, but its recommendation was held back.",
    "provider_satisfies_never_bulk": (
        "It is marked as accepted in bulk, but a recommendation of provider satisfies "
        "is never accepted in bulk."
    ),
}


@dataclass(frozen=True)
class Refusal:
    row_index: int
    control: tuple[str, ...]
    code: str
    reason: str
    # The held-back codes, for a held_back refusal.
    held_back: tuple[str, ...] = ()


@dataclass(frozen=True)
class RowDecision:
    """What to store for one row. `how` None is "nothing recorded"."""

    how: str | None
    recommendation_id: uuid.UUID | None = None
    citations: list[dict[str, Any]] | None = None


class ClaimsError(ValueError):
    """The decisions field could not be read. The message is for the person."""


def parse_claims(raw: str | None) -> dict[int, str] | None:
    """The apply's `decisions` field: a JSON list of
    `{"row_index": int, "how": one of CLAIMABLE}`. None when the field is
    absent or blank (an apply that claims nothing); an empty list is an
    apply from the wizard with no claims."""
    if raw is None or not raw.strip():
        return None
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ClaimsError("decisions is not JSON.") from exc
    if not isinstance(data, list):
        raise ClaimsError("decisions must be a list.")
    claims: dict[int, str] = {}
    for item in data:
        if not isinstance(item, dict) or set(item) != {"row_index", "how"}:
            raise ClaimsError(
                "Each decision is exactly {\"row_index\", \"how\"}. A decision says how "
                "a row's classification was decided and nothing else."
            )
        idx, how = item["row_index"], item["how"]
        if isinstance(idx, bool) or not isinstance(idx, int) or idx < 0:
            raise ClaimsError("A decision's row_index must be a row's position, from 0.")
        if how not in CLAIMABLE:
            raise ClaimsError(
                f"A decision's how must be one of {', '.join(CLAIMABLE)}; got {how!r}."
            )
        if idx in claims:
            raise ClaimsError(f"Row {idx} has two decisions.")
        claims[idx] = how
    return claims


def _ids(control: Any) -> tuple[str, ...]:
    if isinstance(control, str):
        return (control,)
    if isinstance(control, list):
        return tuple(c for c in control if isinstance(c, str))
    return ()


def _recommended(
    rows: Sequence[Mapping[str, Any]], idx: int, control: tuple[str, ...]
) -> Mapping[str, Any] | None:
    """The stored recommendation for this row: the same position and the
    same controls, as the screen matches them (lib/recommendation.ts)."""
    for r in rows:
        if r.get("row_index") == idx:
            return r if set(r.get("control") or ()) == set(control) else None
    return None


def _equals_recommendation(row: Mapping[str, Any], rec: Mapping[str, Any]) -> bool:
    if row.get("classification") != rec.get("classification"):
        return False
    if rec.get("classification") in _CREDITING and rec.get("coverage_basis"):
        return row.get("coverage_basis") == rec.get("coverage_basis")
    return True


def decide(
    *,
    controls: Sequence[Mapping[str, Any]],
    claims: Mapping[int, str] | None,
    from_generate: bool,
    recommendation_id: uuid.UUID | None,
    recommended_rows: Sequence[Mapping[str, Any]] | None,
) -> tuple[dict[int, RowDecision], list[Refusal], list[str]]:
    """What to store for each row of `controls`, the claims refused, and
    problems with the claims as a whole. Nothing may be written while
    either list has anything in it.

    `claims` None with no generate is a file: every row `authored_in_file`.
    `recommended_rows` None means the apply names no generate with a
    record.
    """
    if claims is None and not from_generate:
        return ({i: RowDecision("authored_in_file") for i in range(len(controls))}, [], [])
    claims = dict(claims or {})
    problems = [
        f"A decision names row {i}, and there are {len(controls)} rows."
        for i in sorted(claims)
        if i >= len(controls)
    ]
    refusals: list[Refusal] = []
    out: dict[int, RowDecision] = {}
    for idx, row in enumerate(controls):
        control = _ids(row.get("control"))
        how = claims.get(idx)
        rec = _recommended(recommended_rows, idx, control) if recommended_rows is not None else None
        rec_id = recommendation_id if rec is not None else None

        if how not in ACCEPTED:
            if how is None and rec is not None and _equals_recommendation(row, rec):
                # Equal to its recommendation and nobody said how: not recorded.
                out[idx] = RowDecision(None, rec_id)
            else:
                out[idx] = RowDecision("chosen_by_person", rec_id)
            continue

        def refuse(code: str, held: tuple[str, ...] = (), *, _i=idx, _c=control) -> None:
            refusals.append(Refusal(_i, _c, code, REFUSALS[code], held))

        before = len(refusals)
        if recommended_rows is None:
            refuse("no_recommendation_record")
        elif rec is None:
            refuse("no_recommendation_for_row")
        else:
            if row.get("classification") != rec.get("classification"):
                refuse("classification_differs")
            elif how == "accepted_individually" and not _equals_recommendation(row, rec):
                refuse("coverage_basis_differs")
            if how == "bulk_accepted":
                if rec.get("classification") == "provider_satisfies":
                    refuse("provider_satisfies_never_bulk")
                held = tuple(rec.get("held_back") or ())
                if held:
                    refuse("held_back", held)
        if len(refusals) == before:
            out[idx] = RowDecision(how, rec_id, list(rec.get("citations") or []))
    return out, refusals, problems
