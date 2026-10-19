# hmda-text-to-sql
Converts natural language questions into SQL over a subset of HMDA data, checks each query against the schema before running it, and returns the result rows with a short written answer.

See [docs/architecture.md](docs/architecture.md) for an overview diagram.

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

- FastAPI backend (`POST /api/ask`, `GET /api/health`) with a configurable concurrency limit, and offline API tests with a fake model
- React interface (question form, summary, results table, SQL panel, every response status), served by the API server once built, with offline UI tests

Will be implemented:
- Plain-language answers for other result types, and user-facing caveats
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

## Run the app (single server)

One server, `scripts/serve.py`, serves both the API under `/api` and the built React UI at `/`. It requires the database and `.env` (see above) and will not start without them. Building the UI needs Node 22.12 or newer.

```bash
# once, and again after frontend changes
cd frontend
npm install
npm run build        # writes frontend/dist
cd ..

.venv/bin/python scripts/serve.py
```

Open `http://127.0.0.1:8000` (change with `--host` and `--port`). Keep it on localhost: anyone who can reach the server can spend your API key. Each question asked in the UI is one live, charged API call.

About the build:
- `frontend/dist` is not committed; build it locally as above.
- If there is no build, the server still starts but serves only the API, and prints `No frontend build at ...`. `/` then returns 404.
- The server checks for the build once, at startup. After the first build, restart the server; later rebuilds are picked up without a restart (reload the page).
- Unknown paths under `/api/` return a JSON 404 and are never answered with the UI page.

Check that it is up, without a model call:

```bash
curl http://127.0.0.1:8000/api/health
```

Ask a question (one live API call, charged):

```bash
curl -X POST http://127.0.0.1:8000/api/ask \
  -H 'Content-Type: application/json' \
  -d '{"question": "What is the average loan amount by loan type?"}'
```

The response holds the status, the SQL, the model's explanation and assumptions, the verified population, the columns and rows from the executed query, and the summary text where one exists. Clarifications, refusals, rejected SQL and model errors also come back as HTTP 200, with `status` and `error` saying what happened. Invalid questions (empty, or over 2,000 characters) get HTTP 422. Requests are recorded in `data/logs/requests.jsonl`, as with `scripts/ask.py`. Interactive API docs are at `http://127.0.0.1:8000/docs`.

**Concurrency limit.** At most 2 questions are processed at once by default; a request over the limit gets HTTP 503 with a `Retry-After` header and makes no model call. Change it with:

```bash
.venv/bin/python scripts/serve.py --max-concurrent-requests 1
# or
HMDA_MAX_CONCURRENT_REQUESTS=1 .venv/bin/python scripts/serve.py
```

The flag takes precedence over the environment variable. See `docs/decisions.md` for why.

## Run the frontend with live reload (development)

For working on the UI, use the Vite dev server instead of a build. Start `scripts/serve.py` first (see above), then:

```bash
cd frontend
npm install
npm run dev
```

Open the URL Vite prints. The dev server proxies `/api` to `http://127.0.0.1:8000`; set `API_TARGET` to point it elsewhere. Each question asked in the UI is one live, charged API call.

Frontend checks (offline: `fetch` is mocked, so no request reaches the API):

```bash
cd frontend
npm test
npm run lint
npm run build
```

## Check the SQL against independent reference values

```bash
.venv/bin/python eval/compare_sql_to_reference.py
```

Runs the baseline SQL for "average loan amount by loan type" (originated loans only) and "main denial reasons" (denied applications only), and compares the results with `eval/reference_checks.py`, which computes the same answers from the raw CSV without DuckDB. It exits with status 1 if anything differs.

## Check the evaluation's expected results

```bash
.venv/bin/python eval/compute_expected.py
```

Recomputes the numerical expected answers (q01–q13 in `eval/questions.json`) from the raw CSV and compares them with `eval/expected_results.json`. Like `eval/reference_checks.py`, whose row validation and denial-reason rules it reuses, it uses only the standard library and does not touch DuckDB or the app pipeline. Means are compared within each entry's `mean_tolerance_dollars`; everything else must match exactly. It exits with status 1 and lists the differences if anything disagrees, and never changes the file unless asked:

```bash
.venv/bin/python eval/compute_expected.py --write
```

`--write` replaces only the q01–q13 entries with the computed values. The clarification and refusal entries (q14–q18) are not computed and are left as they are.

## Run the evaluation

```bash
# offline: scripted replies, no API key, no API calls
.venv/bin/python eval/run_eval.py --replies eval/offline_replies.json

# live: one charged API call per question (18 in total)
.venv/bin/python eval/run_eval.py --live
```

Each question in `eval/questions.json` goes through the same pipeline as the app and is scored against `eval/expected_results.json`. One of `--replies` or `--live` is required. Use `--only q01,q10` to run some questions, and `--out DIR` to change where runs are saved (default `data/eval_runs/`).

- **Answered questions** pass when the status matches, the declared and the verified populations both equal the question's population, the result is not truncated, and the expected numbers are in the columns that represent them.
  - **Mapping columns to metrics.** Each metric (count, mean, median) is mapped to one column for the whole result, wherever that column sits. A numeric column whose name clearly names one metric is used for it: `avg_amount` is the mean, `med` the median, `n` or `originated_loans` the count. Columns named like codes or sort helpers (`code`, `part`, `sort_order`) are never metrics. A metric that no column names may use the only unnamed numeric column left.
  - **Guessed mappings.** Any other mapping is guessed from the values. If a guess fits, the question is marked `review`, and the summary lists the guessed columns so a person can confirm them from the SQL. When a metric's column is clear, a matching value in some other column never counts, so swapped means and medians, or a wrong count next to a helper column holding the right number, fail.
  - **Matching rows.** Each expected count, group, denial reason, reporting status and total must match one row, and no row may be left over. Means only have to be within `mean_tolerance_dollars`; everything else must be exact.
  - **Denial results.** When there is a `row_type` column, it decides which kind of item a row can be, and a row with `row_type` `'total'` is the total whatever its label says. Denial reasons must be in the expected order.
- **Clarifications and refusals** are marked `review` when the status matches and no SQL was produced, because the wording needs a person to read it. The wording and what to check are listed in the run summary.

Each run gets a folder holding `records.jsonl` and `summary.json`. `records.jsonl` has one line per question: the score, the SQL, the raw reply, the prompt version, latency, token usage, errors and the result rows. `summary.json` has the verdicts, the items to review, token and latency totals, the model, the prompt version, the git commit and hashes of the input files. The command exits with status 1 if any question fails.

## Run the tests

Run the full suite from the repository root:

```bash
.venv/bin/python -m pytest
```

Run one file, for example only the API tests:

```bash
.venv/bin/python -m pytest tests/test_api.py
```

The whole suite runs offline: it uses a fake model, needs no API key and makes no API calls (the live smoke tests in `docs/llm-smoke-tests.md` are run by hand with `scripts/ask.py`). It requires the database (`scripts/build_db.py`) and the raw CSV; tests that need the database are skipped if it is missing.

| File | Covers |
| --- | --- |
| `tests/test_sql_guard.py` | allowed and rejected queries, the connection's own protections with the validator bypassed, the timeout, row truncation and error messages |
| `tests/test_population.py` | reading the population from the SQL |
| `tests/test_prompt.py` | the system prompt and its schema descriptions |
| `tests/test_pipeline.py` | the pipeline end to end with a fake model, checked against the reference values |
| `tests/test_answer_text.py` | summaries written from result rows |
| `tests/test_frontend_serving.py` | serving the built UI: `/`, assets, API routes and 405s alongside it, JSON 404 for unknown `/api/` paths, and API-only startup without a build (uses a stand-in build, so it does not need `npm run build`) |
| `tests/test_eval_runner.py` | the evaluation runner: the scripted offline run passes and saves every outcome; wrong populations, values, order, missing or extra rows, SQL for unanswerable questions and model errors are caught |
| `tests/test_api.py` | the HTTP API: response for each status, input validation, the concurrency limit (503, slots freed after errors), JSON-safe numbers, and the startup wiring in `scripts/serve.py` |

See `docs/sql-guard.md` for what the guard enforces and the limits of its resource controls.
