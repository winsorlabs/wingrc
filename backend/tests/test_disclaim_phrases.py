"""Which phrases in a row's own text disagree with crediting the vendor,
and on which rows each is read (baseline_import.own_text_disagrees;
Jarrod, 2026-12-31). No database.

The two groups are written out here, not read from the implementation: a
phrase moved between them, added or dropped there fails this file.
"""
from __future__ import annotations

import pytest

from app.baseline_import import (
    _CUSTOMER_DUTY_PHRASES,
    _DENIAL_PHRASES,
    _DISCLAIM_PHRASES,
    _disclaims_coverage,
    own_text_disagrees,
)

DENIALS = [
    "does not implement",
    "does not enforce",
    "does not provide",
    "does not satisfy",
    "does not manage",
    "does not configure",
    "does not control",
    "does not own",
    "does not offer",
    "not implemented by",
    "not enforced by",
    "not provided by",
    "not configured by",
    "not supported by",
    "not managed by",
    "not covered by",
    "outside the scope of",
    "does not cover",
    "no visibility into",
    "cannot enforce",
    "cannot configure",
    "does not have access to",
]
DUTIES = [
    "not the responsibility of",
    "customer is responsible",
    "customer's responsibility",
    "responsibility of the customer",
    "customer must",
    "customer's own",
    "customer-managed",
]


def test_the_two_groups_are_these_and_every_phrase_is_in_exactly_one():
    assert sorted(_DENIAL_PHRASES) == sorted(DENIALS)
    assert sorted(_CUSTOMER_DUTY_PHRASES) == sorted(DUTIES)
    assert set(DENIALS).isdisjoint(DUTIES)
    assert sorted(_DISCLAIM_PHRASES) == sorted(DENIALS + DUTIES)
    assert len(DENIALS) + len(DUTIES) == 29, "the list had 29 phrases before it was split"


@pytest.mark.parametrize("phrase", DENIALS)
def test_a_denial_is_read_on_every_row_that_credits_the_vendor(phrase):
    text = f"Kaseya explicitly states it {phrase} this."
    assert own_text_disagrees("shared", text) == "denial"
    assert own_text_disagrees("provider_satisfies", None, text) == "denial"
    assert own_text_disagrees("customer_owns", text) is None


@pytest.mark.parametrize("phrase", DUTIES)
def test_a_customers_duty_is_read_on_a_provider_satisfies_row_only(phrase):
    text = f"For this control the {phrase} settings apply."
    assert own_text_disagrees("provider_satisfies", text) == "customer_duty"
    assert own_text_disagrees("shared", text) is None
    assert own_text_disagrees("customer_owns", text) is None


def test_a_denial_wins_when_the_text_has_both():
    text = "The customer must set the lockout; the vendor does not enforce it."
    assert own_text_disagrees("provider_satisfies", text) == "denial"
    assert own_text_disagrees("shared", text) == "denial"


def test_the_real_rows():
    """The case the check was written for (2026-09-16), and the phrase
    that swung the marker from 2 rows to 15 between two runs of one CRM."""
    denial = "Kaseya explicitly states it does not implement or enforce logon attempt limitations."
    duty = "The customer must configure alert routing and review the alerts raised."
    assert own_text_disagrees("shared", denial) == "denial"
    assert own_text_disagrees("shared", None, duty) is None
    assert own_text_disagrees("shared", "Exposes configurable settings.", "Enforce them.") is None
    assert own_text_disagrees(None, denial) is None
    assert own_text_disagrees("shared") is None


@pytest.mark.parametrize("phrase", DENIALS + DUTIES)
def test_the_research_merge_still_reads_every_phrase(phrase):
    """importers/research.py reads rows through _disclaims_coverage, which
    has no classification to narrow by: a web page never overrides a row
    whose text disclaims, whichever group the phrase is in."""
    assert _disclaims_coverage(f"Here the {phrase} applies.") is True
