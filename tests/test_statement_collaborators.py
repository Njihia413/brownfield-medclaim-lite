import sqlite3
from datetime import datetime

import pytest

from medclaim.billing import statement
from medclaim.models import Contract, StatementLine


class FrozenDateTime(datetime):
    @classmethod
    def utcnow(cls):
        return cls(2024, 1, 15, 12, 0, 0)


def test_aggregate_charges_sums_remittances_and_tracks_latest_date():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("create table remittances (claim_id text, paid_cents integer)")
        conn.executemany(
            "insert into remittances values (?, ?)",
            [("older", 101), ("older", 202), ("other", 999)],
        )
        claims = [
            {"id": "newer", "service_date": "2024-01-01", "amount_cents": 1001,
             "adjustment_cents": None, "status": None},
            {"id": "older", "service_date": "2023-12-31", "amount_cents": 2000,
             "adjustment_cents": 100, "status": "denied"},
        ]

        charges, adjustments, payments, newest, working = statement._aggregate_charges(
            conn, claims
        )
    finally:
        conn.close()

    assert (charges, adjustments, payments, newest) == (3001, 100, 303, "2024-01-01")
    assert working == [
        {"id": "newer", "service_date": "2024-01-01", "month": "2024-01",
         "charge": 1001, "adjustment": 0, "paid": 0, "status": None},
        {"id": "older", "service_date": "2023-12-31", "month": "2023-12",
         "charge": 2000, "adjustment": 100, "paid": 303, "status": "denied"},
    ]


def test_aggregate_charges_empty():
    assert statement._aggregate_charges(None, []) == (0, 0, 0, None, [])


@pytest.mark.parametrize(
    ("newest", "contract", "expected_date", "rate"),
    [
        ("2023-12-31", Contract(rate_pct=73), "2023-12-31", 73),
        ("2024-01-01", Contract(rate_pct=80), "2024-01-01", 80),
        (None, None, "2024-01-15", 0),
    ],
)
def test_resolve_statement_contract_selects_as_of_date(
    monkeypatch, mocker, newest, contract, expected_date, rate
):
    monkeypatch.setattr(statement, "datetime", FrozenDateTime)
    resolver = mocker.patch.object(statement, "resolve_contract", return_value=contract)

    assert statement._resolve_statement_contract("payer", newest) == (
        expected_date, contract, rate
    )
    resolver.assert_called_once_with("payer", expected_date)


def test_render_empty_statement_exact_format(monkeypatch):
    monkeypatch.setattr(statement, "datetime", FrozenDateTime)

    lines, text = statement._render_statement(
        {"patient_id": "P"}, "payer", [], "2024-01-15", None, 0, 0, 0, 0, 0
    )

    assert lines == []
    assert text == """============================================
PATIENT STATEMENT
Account: P
Payer:   payer
============================================

============================================
Total charges              0
Total adjustments          0
Payments received          0
Balance due                0
Claims on statement: 0
============================================

Summary by service month
--------------------------------------------

Messages
--------------------------------------------
  Your account is paid in full. Thank you.

============================================"""


def test_render_estimates_aging_and_payment_details(monkeypatch):
    monkeypatch.setattr(statement, "datetime", FrozenDateTime)
    working = [
        {"id": "old", "service_date": "2023-10-01", "month": "2023-10",
         "charge": 10001, "adjustment": 200, "paid": 0, "status": "denied"},
        {"id": "paid", "service_date": "2024-01-01", "month": "2024-01",
         "charge": 5000, "adjustment": 0, "paid": 2000, "status": "submitted"},
    ]
    contract = Contract(rate_pct=33, effective_date="2023-01-01")

    lines, text = statement._render_statement(
        {"patient_id": "P"}, "payer", working, "2024-01-01", contract, 33,
        15001, 200, 2000, 12801,
    )

    assert lines == [
        StatementLine("old", "2023-10-01", 10001, False),
        StatementLine("paid", "2024-01-01", 5000, False),
    ]
    assert "Contract as of 2024-01-01: 33% allowed" in text
    assert "  old               10001 [denied]" in text
    assert "      adjustment        -     200" in text
    assert "      you may owe (est)      6501" in text
    assert "Balance due            12801" in text
    assert "Aging  0-30 0  31-60 0  61-90 0  90+ 6501" in text
    assert "** account past due: balance over 90 days **" in text
    assert "  paid           paid     2000  (40% of charge)" in text
    assert "Some claims are still with your insurer" not in text


def test_render_clamps_estimate_and_handles_malformed_service_date(monkeypatch):
    monkeypatch.setattr(statement, "datetime", FrozenDateTime)
    working = [
        {"id": "bad-date", "service_date": "bad-date", "month": "bad-dat",
         "charge": 100, "adjustment": 99, "paid": 0, "status": None},
    ]

    lines, text = statement._render_statement(
        {"patient_id": "P"}, "payer", working, "bad-date", None, 50, 100, 99, 0, 1
    )

    assert lines == [StatementLine("bad-date", "bad-date", 100, False)]
    assert "Estimated to owe" not in text
    assert "Aging" not in text
    assert "account past due" not in text
    assert "Claims on statement: 1" in text
