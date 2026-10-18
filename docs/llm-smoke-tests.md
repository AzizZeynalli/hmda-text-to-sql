# LLM smoke tests (development)

These are development smoke tests, not a full evaluation. On 2026-10-18, I made three live requests across the two assignment examples. The denial question was manually rerun after a prompt change. These runs check the pipeline end to end; they do not establish accuracy on new questions. A proper evaluation needs a larger question set with known answers, including ambiguous and unanswerable questions, and
several runs per question, because the model's replies vary from run to run.

## Setup

- Model `claude-sonnet-5-5`, effort `medium`, adaptive thinking, structured JSON replies.
- One model call per request. No automatic retries or fallback model.
- Pipeline: `backend/pipeline.py` with the SQL guard (`backend/sql_guard.py`) and the population
  check (`backend/population.py`). Run with `scripts/ask.py "<question>" --save <file>`.
- Sources for this document:
  - **Prompt versions, statuses, latencies and token usage:** the request records in
    `data/logs/requests.jsonl`.
  - **Result rows:** the JSON files written by `--save`.
  - **Expected values:** `eval/reference_checks.py`, which computes the answers straight from the raw
    CSV with the Python standard library and never uses DuckDB or the pipeline.

  The log and the saved outputs stay local: `data/` is not committed, and the saved files were
  written outside the repository.

Means are compared with a tolerance of $0.005, because DuckDB means are doubles and the
reference means are exact. Counts and medians must match exactly.

## Summary

| Run | Request id | Question | Prompt version | Status | Model latency | Output tokens |
|---|---|---|---|---|---|---|
| 1 | `1f821700…` | What is the average loan amount by loan type? | `e11fb029a83c` | `answered` | 4.8 s | 340 |
| 2 | `a974937d…` | What were the main denial reasons? | `e11fb029a83c` | `population_unverified` | 7.4 s | 708 |
| 3 | `c23b24c0…` | What were the main denial reasons? | `d3a2e4539862` | `answered` | 9.8 s | 1,426 |

Runs 1 and 3 match the reference values in every row. Run 2 was rejected before execution, as
designed, and returned no rows.

## Run 1: average loan amount by loan type (answered)

The model declared the population `action_taken [1]`, the default for loan amounts (originated
loans). The guard accepted the SQL, and the population check read the same population from it.

```sql
SELECT lt.label AS loan_type, a.loan_type AS loan_type_code, AVG(a.loan_amount) AS mean_loan_amount,
       MEDIAN(a.loan_amount) AS median_loan_amount, COUNT(*) AS record_count
FROM applications a JOIN loan_type_labels lt ON lt.code = a.loan_type
WHERE a.action_taken = 1
GROUP BY lt.label, a.loan_type
ORDER BY a.loan_type
```

| Loan type | Count (live / reference) | Mean (live / reference) | Median (live / reference) | |
|---|---|---|---|---|
| Conventional | 88,315 / 88,315 | 671,327.46 / 671,327.46 | 455,000 / 455,000 | match |
| FHA | 9,128 / 9,128 | 621,573.18 / 621,573.18 | 605,000 / 605,000 | match |
| VA | 2,346 / 2,346 | 710,106.56 / 710,106.56 | 655,000 / 655,000 | match |
| USDA RHS/FSA | 16 / 16 | 241,875.00 / 241,875.00 | 245,000 / 245,000 | match |

All four loan types are present, and no rows were truncated.

## Run 2: main denial reasons (rejected)

The model declared `action_taken [3]` (denied applications) and followed the combined-result rule:
reason rows, one row per reporting status, and a total. The guard accepted the SQL. The population
check rejected it with `population_unverified`:

> action_taken is used where the population cannot be verified: a.action_taken = 3

To force a row for each status even when its count is 0, the model joined a list of statuses to
`applications` and put the population filter inside the join condition and under `OR`:

```sql
... FROM (SELECT 'exempt' AS status UNION ALL SELECT 'not_applicable' UNION ALL SELECT 'blank') s
LEFT JOIN applications a ON a.denial_reason_status = s.status AND a.action_taken = 3
WHERE a.action_taken = 3 OR a.row_id IS NULL
GROUP BY s.status ...
```

The population check reads populations only from `= <integer>` or `IN (<integers>)` conditions
combined with `AND` in the `WHERE` of each query part that reads `applications`. A filter inside
`JOIN ... ON` or `OR` is outside those shapes, so the check rejected the query instead of guessing.
The request ended there; the model was not asked again.

**Diagnostic (local only, not part of the pipeline run).** Afterwards I ran the rejected SQL
directly through the guard, with no model call. It fails in DuckDB too: the query sorts with
`ORDER BY CASE ...` over a `UNION`, and DuckDB allows only output column names there
(`Binder Error: Could not ORDER BY column "CASE ..."`). So even with a looser population check, this
query would not have returned results.

## Prompt changes before run 3

Between runs 2 and 3 the only change was two new lines in the SQL rules of
`backend/context/domain_rules.md`:

1. "For a row that must appear even when its count is 0, use one aggregate without GROUP BY per
   value, each with its own WHERE." This addresses the zero rows: an aggregate with no `GROUP BY`
   always returns one row, and each part keeps its own population filter in `WHERE`.
2. "ORDER BY over a UNION may only name output columns; add a sort column if needed." This
   addresses the DuckDB error.

The prompt version changed from `e11fb029a83c` to `d3a2e4539862`, because the version is a hash of
the system prompt and the reply schema. The population check (`backend/population.py`), the guard
and the rest of the pipeline code did not change: file modification times show that all code was
last changed before run 1, and `domain_rules.md` was the only file changed between runs 2 and 3.

## Run 3: main denial reasons, after the prompt changes (answered)

The model declared `action_taken [3]`. The guard accepted the SQL, and the population check
verified `action_taken [3]`: every query part that reads `applications` has `action_taken = 3` in
its own `WHERE`. The model followed both new rules. It wrote one aggregate per reporting status,
and added a `sort_group` column for ordering.

```sql
SELECT 'reason' AS row_type, 1 AS sort_group, CAST(d.reason_code AS INTEGER) AS reason_code,
       l.label AS label, COUNT(DISTINCT a.row_id) AS record_count
FROM applications a
JOIN denial_reasons d ON d.row_id = a.row_id
JOIN denial_reason_labels l ON l.code = d.reason_code
WHERE a.action_taken = 3
GROUP BY d.reason_code, l.label
UNION ALL
SELECT 'no_reason_status', 2, CAST(NULL AS INTEGER), 'exempt', COUNT(*)
FROM applications WHERE action_taken = 3 AND denial_reason_status = 'exempt'
UNION ALL
SELECT 'no_reason_status', 2, CAST(NULL AS INTEGER), 'not_applicable', COUNT(*)
FROM applications WHERE action_taken = 3 AND denial_reason_status = 'not_applicable'
UNION ALL
SELECT 'no_reason_status', 2, CAST(NULL AS INTEGER), 'blank', COUNT(*)
FROM applications WHERE action_taken = 3 AND denial_reason_status = 'blank'
UNION ALL
SELECT 'total', 3, CAST(NULL AS INTEGER), 'total denied applications', COUNT(*)
FROM applications WHERE action_taken = 3
ORDER BY sort_group, record_count DESC, reason_code
```

(Formatted for reading. The model repeated the column aliases in every part; the request log holds
the exact text.)

| Row | Live | Reference | |
|---|---|---|---|
| Reason 1: Debt-to-income ratio | 17,133 | 17,133 | match |
| Reason 3: Credit history | 7,309 | 7,309 | match |
| Reason 4: Collateral | 6,618 | 6,618 | match |
| Reason 7: Credit application incomplete | 6,567 | 6,567 | match |
| Reason 9: Other | 5,946 | 5,946 | match |
| Reason 6: Unverifiable information | 2,702 | 2,702 | match |
| Reason 5: Insufficient cash | 2,035 | 2,035 | match |
| Reason 2: Employment history | 435 | 435 | match |
| Reason 8: Mortgage insurance denied | 10 | 10 | match |
| Status: exempt (code 1111) | 156 | 156 | match |
| Status: not applicable (code 10) | 0 | 0 | match |
| Status: blank | 0 | 0 | match |
| Total denied records (`action_taken = 3`) | 39,848 | 39,848 | match |

Checks on these results:

- **Order.** The reasons come back in the reference order: count descending, then code.
- **Overlap.** The reason counts add up to 48,755, more than the 39,848 denied records, because a
  record can cite up to four reasons. The rows are counts of records per reason and must not be
  added up.
- **No lost records.** 39,692 records with at least one reason plus 156 exempt records make 39,848,
  the total.
- **Zero rows.** The two statuses with no records still appear as rows with 0, as the rules
  require. Their order relative to each other is arbitrary, since they tie at 0.

## What these runs show, and what they do not

They show:

- The pipeline works end to end with the live model: one call, a structured reply, the guard, the
  population check, execution and logging.
- On these two questions, every number shown came from the executed query and matched the
  independent reference.
- A query whose population cannot be read from the SQL is rejected before it runs, and is not
  retried.

They do not show:

- **How accurate the system is.** There were three live requests across two questions. The denial question was manually rerun after a prompt change. Run 3 came
  after a prompt change made in response to run 2's failure on the same question, so its success
  is not unbiased evidence of how the prompt does on new questions.
- **How the system handles other kinds of questions.** No clarification or refusal was tested
  live. Those paths are covered only by offline tests with a fake model (`tests/test_pipeline.py`).
- **Whether replies are repeatable.** Sonnet 5.5 does not accept a temperature setting, and a rerun
  could produce different SQL.
- **The answer text.** Plain-language answers and caveats are not implemented yet.
