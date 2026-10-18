# hmda-text-to-sql
Converts natural language questions into SQL over a subset of HMDA data, checks each query against the schema before running it, and returns the result rows with a short written answer.

## Current status
Implemented:
- data profiling
- duckdb ingestion (preserve all source rows)
- reference calculations and SQL comparisons for average loan amount by loan type and main denial reasons
- SQL guard: validation and restricted execution of a single read-only query (see `docs/sql-guard.md`)
- Sonnet integration with structured SQL, clarification and refusal responses
- population checks and request logging
- offline pipeline tests using fake model
- live smoke tests for both assignment examples (see docs/llm-smoke-tests.md)
- plain-language answers for loan amounts by loan type and for denial reasons, written by code from the result rows (`backend/answer_text.py`)

Will be implemented:
- Plain-language answers for other result types, and user-facing caveats
- FastAPI backend
- React interface
- Broader question evaluation


## Setup

Requires Python 3.11 or newer.

```bash
python3.11 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Place the dataset at `data/raw/county_06037-06083.csv` (2024 HMDA, Los Angeles and Santa Barbara counties). The `data/` directory is not committed.

## Build the database

```bash
.venv/bin/python scripts/build_db.py
```

This reads the CSV without modifying it and builds `data/hmda.duckdb`, keeping all 208,881 rows. If a validation check fails, the temporary build is removed and any existing database is left unchanged.

## Ask a question

Copy `.env.example` to `.env` and set `ANTHROPIC_API_KEY`:

```bash
cp .env.example .env
```

Then run:

```bash
.venv/bin/python scripts/ask.py "What is the average loan amount by loan type?"
```

Live questions require an Anthropic API key and incur API charges.

## Check the SQL against independent reference values

```bash
.venv/bin/python eval/compare_sql_to_reference.py
```

Runs the baseline SQL for "average loan amount by loan type" (originated loans only) and "main denial reasons" (denied applications only), and compares the results with `eval/reference_checks.py`, which computes the same answers from the raw CSV without DuckDB. It exits with status 1 if anything differs.

## Run the tests

```bash
.venv/bin/python -m pytest
```

Requires the database (`scripts/build_db.py`) and the raw CSV. The tests cover the SQL guard: allowed and rejected queries, the connection's own protections with the validator bypassed, the timeout, row truncation and error messages. See `docs/sql-guard.md` for what the guard enforces and the limits of its resource controls.
