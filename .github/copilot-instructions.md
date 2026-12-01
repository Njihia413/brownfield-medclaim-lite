# Copilot instructions — med-claim-lite

Inherited healthcare claims & patient billing service (Python 3.12, SQLite, FastAPI at the
API layer only). No Docker, no network. Read `docs/domain-primer.md` and `docs/adr/` before
changing billing or claims logic — most "strange" code is explained there.

## Commands

```bash
python -m pip install -e ".[dev]"   # setup (a .venv/ may already exist)
make seed                            # rebuild medclaim.db from seed/data/*.json (deterministic)
make test                            # seed + full pytest suite (fast, should be green)
make lint                            # ruff check . (only era-3 code is linted)
make run                             # uvicorn medclaim.api:app on :8000

pytest tests/test_claims.py::test_modern_void_records_in_void_log   # single test
pytest -k contract                                                  # by keyword
```

Tests never touch `medclaim.db`: each test builds a fresh seeded DB in `tmp_path`. Only run
`python seed/generate.py` if you intend to change the committed seed JSON.

## Era-3 style: required for all new code

The codebase spans three eras (ADR-001). **New code follows era 3** (`medclaim/api.py`,
`medclaim/db.py` are the reference). Era-3 means:

- Module docstring stating purpose; docstrings on public functions.
- `from __future__ import annotations` at the top; full type hints (`str | None`, `list[...]`).
- Pydantic models only at the HTTP boundary (`api.py`); internally use the dataclasses in
  `medclaim/models.py` (`Statement`, `StatementLine`, `Contract`) rather than raw rows/tuples.
- `api.py` stays thin: endpoints delegate to `billing/` / `claims/` functions and map results
  into `*Out` Pydantic models.
- Get connections only via `medclaim.db.connect()` (returns `sqlite3.Row` rows, FKs on);
  always close in `try/finally`. Parameterized SQL only (`?` placeholders).
- Must pass `ruff check .` (line length 100). Put new modules where ruff can see them — files
  under `medclaim/billing`, `claims`, `repo`, `notify` are excluded from lint.
- Naming: use `patient_id` (not era-1 `pat_id` / `member_ref`), `*_cents` for money.

**Do not restyle legacy code.** Era-1/era-2 modules (`billing/`, `claims/`, `repo/`,
`notify/`) are intentionally not lint-clean. Change them only when the task requires it, write
or update a test first, and keep the diff surgical — no drive-by renames, reformatting, or
lint fixes.

## Architecture (big picture)

- `db.py` holds a **process-global active DB path** (`set_active_db`, env `MEDCLAIM_DB`).
  Seed builder, API, and tests all repoint it rather than passing connections around.
  `db.SCHEMA` is the single source of truth for tables.
- `billing/statement.py::build_statement()` is a monolithic era-1 function: queries patient +
  claims + remittances, resolves the contract, computes totals, renders text (attached as an
  undeclared `stmt.rendered_text`), and **inserts a `statements` row** on every call.
- Two data-access patterns coexist: `notify/` uses the `repo/` repository classes; `billing/`
  and most of `claims/` run SQL directly. Don't assume `repo/` is the only data path — a fix
  to a query may be needed in both places.
- `billing/aging_report.py` is dead (never imported, never shipped) — don't build on it.

## Domain invariants (break these and you've shipped a bug)

- **Money is integer cents everywhere.** Comments that say "dollars"/"USD" are wrong; trust the
  integers. Convert to dollars only for human-facing output.
- `balance = total charges − total adjustments − payments received`. The contract
  allowed-rate estimate is informational and does not feed the balance.
- **`claims.is_deleted` is tri-state** (ADR-002): `1` = voided, `0` = active, `NULL` = era-1
  active row. Statement/history queries must filter `is_deleted IS NOT 1`, never
  `= 0` (that dropped all era-1 claims — a real incident).
- Voiding: new code calls `claims.void_claim()` (sets `is_deleted = 1` + writes `void_log`).
  `void_claim_legacy()` writes only `void_log` and still has callers; `void_log.method`
  records which path ran.
- Contracts renew; the correct rate depends on the **claim service date** (ADR-003). Statement
  code must go through `billing.contracts.resolve_contract(payer_id, service_date)`; use
  `contract_for_date`, not `current_contract`. Seed data: BCBS-001 renews 2024-01-01 (80% → 70%).
- Patient **name and MRN are PHI and must never appear in logs**.
- `render_statement_legacy()` and the `/patients/{id}/statement.txt` endpoint are frozen
  (ADR-004): a downstream job parses that exact fixed-width text. Don't extend, delete, or
  "modernise" them; column widths in rendered text are load-bearing.

Known open defects documented in `docs/adr/` and `docs/tickets/` (e.g. ADR-003's
`resolve_contract` ignoring the date, legacy void not hiding claims, legacy void logging PHI)
are tracked work — fix them only when the task is that ticket, with a failing test first.

## Tests

- Use the `client` fixture (activates a fresh seeded temp DB) and `seed` fixture
  (`seed.claim(patient_id=..., amount_cents=...)`, `seed.claims(...)`) from
  `tests/conftest.py`. Tests call module functions directly, not HTTP.
- Seeded patients like `P-1042`, `P-1077`, `P-2001` are stable across runs.
- Patch where a name is *used*, e.g. `mocker.patch("medclaim.billing.statement.resolve_contract")`
  — `statement.py` imports `resolve_contract` into its own namespace on purpose.
- Write amounts with underscores in cents (`15_000` = $150.00).
