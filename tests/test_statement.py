from datetime import datetime

import pytest

from medclaim import db
from medclaim.billing import statement
from medclaim.claims import void_claim, void_claim_legacy
from medclaim.models import StatementLine


class FrozenDateTime(datetime):
    @classmethod
    def utcnow(cls):
        return cls(2024, 1, 15, 12, 0, 0)


@pytest.fixture
def statement_patient(client, monkeypatch):
    monkeypatch.setattr(statement, "datetime", FrozenDateTime)
    conn = db.connect()
    try:
        conn.execute(
            "insert into patients (patient_id, name, mrn, payer_id) values (?, ?, ?, ?)",
            ("TEST-PATIENT", "Test Patient", "TEST-MRN", "TEST-PAYER"),
        )
        conn.executemany(
            "insert into contracts (payer_id, effective_date, end_date, rate_pct) "
            "values ('TEST-PAYER', ?, ?, ?)",
            [
                ("2023-01-01", "2023-12-31", 60),
                ("2024-01-01", None, 80),
            ],
        )
        conn.commit()
    finally:
        conn.close()
    return "TEST-PATIENT"


def insert_claims(rows):
    conn = db.connect()
    try:
        conn.executemany(
            "insert into claims (id, patient_id, payer_id, service_date, amount_cents, "
            "adjustment_cents, status, is_deleted) "
            "values (?, 'TEST-PATIENT', 'TEST-PAYER', ?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()


def insert_payment(claim_id, amount):
    conn = db.connect()
    try:
        conn.execute(
            "insert into remittances (id, claim_id, paid_cents, posted_date) "
            "values (?, ?, ?, '2024-01-15')",
            ("payment-" + claim_id, claim_id, amount),
        )
        conn.commit()
    finally:
        conn.close()


def assert_statement(stmt, lines, charges, adjustments, balance):
    assert stmt.patient_id == "TEST-PATIENT"
    assert stmt.lines == lines
    assert stmt.total_charges_cents == charges
    assert stmt.total_adjustments_cents == adjustments
    assert stmt.balance_cents == balance
    assert stmt.statement_id is not None
    assert stmt.statement_id.startswith("STMT-")

    conn = db.connect()
    try:
        rows = conn.execute(
            "select patient_id, generated_at, total_charges_cents, "
            "total_adjustments_cents, balance_cents from statements where id = ?",
            (stmt.statement_id,),
        ).fetchall()
    finally:
        conn.close()
    assert [tuple(row) for row in rows] == [
        ("TEST-PATIENT", "2024-01-15T12:00:00", charges, adjustments, balance)
    ]


def test_simple_unpaid_claim(statement_patient):
    insert_claims([("S", "2024-01-10", 10_000, 0, "submitted", 0)])

    stmt = statement.build_statement(statement_patient)

    assert_statement(stmt, [StatementLine("S", "2024-01-10", 10_000, False)], 10_000, 0, 10_000)
    assert "Contract as of 2024-01-10: 80% allowed" in stmt.rendered_text
    assert "      you may owe (est)      2000" in stmt.rendered_text
    assert "Estimated to owe        2000" in stmt.rendered_text
    assert "Claims on statement: 1" in stmt.rendered_text


def test_render_statement_csv_uses_dollars_and_includes_totals(statement_patient):
    insert_claims([
        ("CSV1", "2024-01-10", 10_000, 500, "submitted", 0),
    ])

    stmt = statement.build_statement(statement_patient)

    csv_text = statement.render_statement_csv(stmt)

    assert csv_text == (
        "claim_id,service_date,charge,voided,total_charges,total_adjustments,balance\r\n"
        "CSV1,2024-01-10,100.00,false,,,\r\n"
        "TOTAL,,,,100.00,5.00,95.00\r\n"
    )


def test_multiple_claims_grouped_by_month_and_status(statement_patient):
    insert_claims([
        ("M1", "2023-12-15", 10_000, 0, "submitted", 0),
        ("M2", "2024-01-10", 5_000, 0, "denied", 0),
    ])
    insert_payment("M1", 2_500)

    stmt = statement.build_statement(statement_patient)

    assert_statement(
        stmt,
        [
            StatementLine("M1", "2023-12-15", 10_000, False),
            StatementLine("M2", "2024-01-10", 5_000, False),
        ],
        15_000, 0, 12_500,
    )
    text = stmt.rendered_text
    december = text.index("Service month 2023-12")
    january = text.index("Service month 2024-01")
    assert december < january
    assert "      payer paid        -    2500" in text[december:january]
    assert "you may owe (est)" not in text[december:january]
    assert "  M2                 5000 [denied]" in text
    assert "      you may owe (est)      1000" in text
    assert "  2023-12    charges    10000  adjust        0" in text
    assert "  2024-01    charges     5000  adjust        0" in text
    assert "  M1             paid     2500  (25% of charge)" in text
    assert "  payments total          2500" in text
    assert "Claims on statement: 2" in text
    assert "Some claims are still with your insurer" not in text


def test_adjusted_claim(statement_patient):
    insert_claims([("A", "2024-01-10", 10_000, 500, "submitted", 0)])

    stmt = statement.build_statement(statement_patient)

    assert_statement(stmt, [StatementLine("A", "2024-01-10", 10_000, False)], 10_000, 500, 9_500)
    assert "      adjustment        -     500" in stmt.rendered_text
    assert "      you may owe (est)      1500" in stmt.rendered_text
    assert "Estimated to owe        1500" in stmt.rendered_text
    assert "  Adjustments reflect discounts or\n  corrections already applied to your\n  account." in (
        stmt.rendered_text
    )


def test_voids_and_legacy_null_flags(statement_patient):
    insert_claims([
        ("V0", "2024-01-08", 1_000, 0, "submitted", 0),
        ("VN", "2024-01-09", 2_000, 0, "submitted", None),
        ("V1", "2024-01-10", 3_000, 200, "submitted", 0),
        ("VL", "2024-01-11", 4_000, 0, "submitted", 0),
    ])
    insert_payment("V1", 500)
    void_claim("V1", reason="duplicate")
    void_claim_legacy("VL", reason="correction")

    stmt = statement.build_statement(statement_patient)

    assert_statement(
        stmt,
        [
            StatementLine("V0", "2024-01-08", 1_000, False),
            StatementLine("VN", "2024-01-09", 2_000, False),
            StatementLine("VL", "2024-01-11", 4_000, False),
        ],
        7_000, 0, 7_000,
    )
    assert "V1" not in stmt.rendered_text
    assert "  VL                 4000" in stmt.rendered_text
    assert "Payments received          0" in stmt.rendered_text
    assert "Claims on statement: 3" in stmt.rendered_text


@pytest.mark.parametrize(
    ("include_new_period", "as_of", "estimated", "balance"),
    [
        (False, "2023-12-31", 2_000, 10_000),
        (True, "2024-01-01", 4_000, 20_000),
    ],
)
def test_contract_renewal_boundary_uses_latest_rate(
    statement_patient, mocker, include_new_period, as_of, estimated, balance
):
    claims = [("B1", "2023-12-31", 10_000, 0, "submitted", 0)]
    lines = [StatementLine("B1", "2023-12-31", 10_000, False)]
    if include_new_period:
        claims.append(("B2", "2024-01-01", 10_000, 0, "submitted", 0))
        lines.append(StatementLine("B2", "2024-01-01", 10_000, False))
    insert_claims(claims)
    resolver = mocker.spy(statement, "resolve_contract")

    stmt = statement.build_statement(statement_patient)

    assert_statement(stmt, lines, balance, 0, balance)
    resolver.assert_called_once_with("TEST-PAYER", as_of)
    assert f"Contract as of {as_of}: 80% allowed" in stmt.rendered_text
    assert stmt.rendered_text.count("      you may owe (est)      2000") == len(lines)
    assert f"Estimated to owe  {estimated:10d}" in stmt.rendered_text
    assert f"Claims on statement: {len(lines)}" in stmt.rendered_text
