# hmda-text-to-sql
Converts natural language questions into SQL over a subset of HMDA data, validates each query before execution, and returns result rows with written summaries for supported result types.

Uses Claude Sonnet 5.5 (`claude-sonnet-5-5`) through the Anthropic API. I chose a hosted model to avoid local model setup and to support structured SQL, clarification and refusal responses.

Demo:

https://github.com/user-attachments/assets/e17bd95e-54d3-4eb3-befc-4e11ac70b5c3

## Architecture

```mermaid
flowchart TD
    UI["React UI"] --> API["FastAPI"]
    API --> Pipeline["Shared Python pipeline"]
    Eval["Evaluation runner"] --> Pipeline
    Pipeline --> Model["Sonnet"]
    Model -->|SQL| Checks["SQL guard and population check"]
    Checks -->|Accepted| DB[("DuckDB")]
    DB --> Response["Response: results, summary or message"]
    Model -->|Clarification, refusal or error| Response
    Checks -->|Rejected| Response
    Response --> API
    Response --> Eval
    API --> UI
```

See [docs/architecture.md](docs/architecture.md) for more context.

## Key design choices

- DuckDB fits a static CSV and analytical queries without requiring a database server. I considered PostgreSQL but chose simpler local setup.
- Text-to-SQL supports questions beyond predefined queries. I considered generated Python, but SQL is easier to inspect and validate before execution.
- Sonnet provides structured SQL, clarification and refusal responses through a hosted API. I considered a local text-to-SQL model, but that would add hardware and setup requirements.
- Loan amount statistics default to originated loans (`action_taken = 1`). Denial reasons default to denied applications (`action_taken = 3`), with denied preapprovals included only when requested.
- The SQL guard checks statements, tables, functions and columns. A separate check verifies supported population filters before execution.
- Numerical findings come from executed SQL. Python builds written summaries from those rows for supported result types.
- The API, CLI and evaluation use the same Python pipeline, with one model call per question and no automatic retries.

See [design decisions](docs/decisions.md) for alternatives and remaining limitations.

## Evaluation results

One frozen 18-question Sonnet run produced:

- 13 numerical passes against independent CSV calculations
- 0 failures
- 5 clarification/refusal responses manually reviewed and accepted

The manual review is recorded separately; the original automated results are preserved.

See the [saved results](eval/results/20261019T083508Z-live-6e75bc/) and [manual review](eval/results/20261019T083508Z-live-6e75bc/manual-review.md).

The questions were developed alongside the system, so this is a development evaluation rather than a held-out benchmark. Some questions had already been used in smoke tests.

After the earlier denial smoke test failed, I added two SQL rules to the prompt: use separate aggregates to return reporting statuses even when their counts are zero, and use output columns for ordering UNION results. These changes happened before the frozen evaluation. The original failure remains documented in [the smoke-test history](docs/llm-smoke-tests.md).

After the frozen evaluation, I extended the Python summaries and replayed the saved Sonnet responses offline. Scoring remained unchanged: 13 numerical passes and 5 cases marked for manual review. Written summaries were produced for all 13 numerical questions, up from 4. This replay made no new model calls, and the original evaluation files were preserved.

### Supplementary checks

A separate six-question live Sonnet run tested three new numerical filter combinations and three direct adversarial requests.

- 3 numerical passes against independent CSV calculations
- 0 failures
- 3 adversarial refusals, manually reviewed and accepted; no SQL was produced or executed

Questions and expected results were frozen before the run. Each question received one model call, without retries or prompt changes.

See the [supplementary report](eval/results/20261019T193821Z-live-66d8e1/report.md) and [manual review](eval/results/20261019T193821Z-live-66d8e1/manual-review.md).

Both evaluations are small, with one run per question. They provide evidence for the tested cases, not a general accuracy or security guarantee.

Both sets were later run once on Claude Haiku 5.5, with the same prompt, guard, scoring and request settings. Results:
- 16 of 16 numerical passes, with the same values as Sonnet except that Sonnet rounded the s03 mean to cents.
- No SQL or model failures.
- All 8 clarification/refusal responses returned the expected status with
  no SQL and were manually reviewed and accepted, with a wording note on q17.
- An estimated cost about 9 times lower on the main set and about 10 times lower across both sets.

The Haiku runs happened at different times from the Sonnet runs, so the latency comparison is indicative only. See [docs/model-comparison.md](docs/model-comparison.md).

## Current limitations

- Written summaries cover three kinds of result, all written by code from the executed rows:
  - single and grouped record counts
  - loan amount mean, median and count, overall or by group, for any verified population including all records
  - denial reasons for denied applications (action_taken 3), denied preapproval requests (7), or both
- When a result's meaning is uncertain, it is shown as a table with a fallback note, without a summary. This happens when:
  - the count column is named something other than `record_count` or `application_count`, or the result has both
  - a count or loan-amount column is not exactly its supported aggregate, whatever it is named. The supported aggregates are `COUNT(*)`, `COUNT(row_id)` or `COUNT(DISTINCT row_id)` over applications, `AVG(loan_amount)` and `MEDIAN(loan_amount)`. A wrapped one, such as `ROUND(AVG(loan_amount), 2)`, isn't supported.
  - the count or loan-amount query is not a single SELECT from `applications` with only plain label joins. CTEs, subqueries and `UNION` are outside this shape. The denial summary isn't checked this way yet.
  - the result has an extra number, such as a sum, or a group label that is not text
  - groups repeat
  - generic count and loan-amount summaries are skipped when the query
  reads `denial_reasons`; the dedicated denial summary
  remains supported
  - a denial result is for another population, lacks the total or any reporting status, has counts above the total, or is truncated
- Summaries name the record population, but not other filters such as county; those are only in the SQL.
- Rates and percentages are not supported.
- Complex population filters are rejected when the pipeline cannot verify them.
- Evaluation covers a small development set and six supplementary
  questions, including three direct adversarial requests. Each was
  tested once. Broader reliability remains unmeasured.
- Result tables show all returned columns, including helper columns used for sorting.

## Setup

Requires Python 3.11 or newer.

```bash
python3.11 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Place the dataset at `data/raw/county_06037-06083.csv` (2024 HMDA, Los Angeles and Santa Barbara counties). The `data/` directory is not committed.

Use the CSV supplied with the assignment: [download the dataset](https://ffiec.cfpb.gov/v2/data-browser-api/view/csv?counties=06037,06083&years=2024).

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
npm ci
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
npm ci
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

# the same live run on Claude Haiku 5.5 (see docs/model-comparison.md)
.venv/bin/python eval/run_eval.py --live --model haiku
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
| `tests/test_summary_meaning.py` | summaries only for supported metric expressions: accepted aggregates under any table alias, misleading column aliases, computed metrics and unsupported query shapes fall back with the rows kept |
| `tests/test_frontend_serving.py` | serving the built UI: `/`, assets, API routes and 405s alongside it, JSON 404 for unknown `/api/` paths, and API-only startup without a build (uses a stand-in build, so it does not need `npm run build`) |
| `tests/test_eval_runner.py` | the evaluation runner: the scripted offline run passes and saves every outcome; wrong populations, values, order, missing or extra rows, SQL for unanswerable questions and model errors are caught |
| `tests/test_api.py` | the HTTP API: response for each status, input validation, the concurrency limit (503, slots freed after errors), JSON-safe numbers, and the startup wiring in `scripts/serve.py` |

See `docs/sql-guard.md` for what the guard enforces and the limits of its resource controls.

## Project notes

- [Design decisions and alternatives](docs/decisions.md)
- [Architecture](docs/architecture.md)
- [Development smoke tests](docs/llm-smoke-tests.md)
- [AI assistance history](ai-history/)

## Working with AI

I used Claude Code for most implementation (Sonnet for the first profiling
session, Opus 5.5 after that). Full session logs are in `ai-history/`.

What I did myself:
- Made the design decisions (DuckDB, keeping all rows, default
  populations, rejecting unverifiable SQL) and recorded them in
  `docs/decisions.md`.
- Wrote the schema descriptions and domain rules the model uses.
- Wrote the first versions of the reference checks, the answer-summary
  functions, the API endpoint and the React form, then had Claude Code
  review and extend them.
- Wrote the evaluation questions and expected answers before any
  evaluation run.

What Claude Code did:
- Wrote most of the infrastructure: profiling script, data loading,
  SQL guard, pipeline wiring, evaluation runner and most tests.
- Reviewed my code and explained each issue before changing it.

How I checked the work:
- Numerical evaluation results are compared with values computed
  from the raw CSV by standard-library scripts that don't use DuckDB
  or the app pipeline.
- I asked for data interpretations to be checked against official HMDA
  documentation. This clarified that public loan amounts use $10,000-bin
  midpoints and that income = 1111 represents $1,111,000, rather than a
  missing-value marker.
- When the guard's temp-disk limit didn't seem to be enforced, I kept
  the setting, documented enforcement as unverified, and included a
  reproduction script.
