# Evaluation run: Claude Sonnet 5.5, 18 questions

Run `20261019T083508Z-live-6e75bc`, 2026-10-19 08:35 UTC.

**Result: 13 of 13 answerable questions passed, 0 failed. 5 clarification and refusal cases are waiting for manual review.** Manual-review cases are not counted as passes.

| Verdict | Questions |
| --- | --- |
| Pass (scored automatically) | 13: q01–q13 |
| Fail | 0 |
| Manual review (wording) | 5: q14–q18 |

This is one run with one sample per question. It shows the pipeline can answer this question set correctly. It doesn't measure how often it does: the model is not deterministic, and a repeated run could differ.

## Setup

**Frozen inputs.** The run used the committed state, without editing code, prompt or expectations before or during it.

| Item | Value |
| --- | --- |
| Git commit | `7f98e564bdd6` ("added evaluation runner with metric-aware scoring and offline tests"), no uncommitted changes |
| Prompt version | `9f953ba414f8` (hash of the system prompt and reply schema) |
| Questions | `eval/questions.json`, SHA-256 `a09c9913e34e…` |
| Expected results | `eval/expected_results.json`, SHA-256 `c05591f651bb…` |
| Dataset | `data/raw/county_06037-06083.csv` (2024 HMDA, Los Angeles and Santa Barbara counties, 208,881 rows), SHA-256 `13a8440eea7b…`; the database was built from it by `scripts/build_db.py` |

Before the run:
- `eval/compute_expected.py` confirmed that the expected results for q01–q13 match values computed directly from the CSV. That script uses only the standard library, not DuckDB or the app pipeline.
- The offline test suite passed (333 tests).

**Model and pipeline.** Each question went through `pipeline.answer_question`, the same code path the app uses.

| Setting | Value |
| --- | --- |
| Model | `claude-sonnet-5-5` via the Anthropic API |
| Effort / thinking | `medium` / adaptive |
| Output format | structured JSON (SQL, clarification or refusal) |
| Max tokens / timeout | 16,000 / 120 s |
| Calls per question | exactly 1: SDK retries off (`max_retries=0`), no pipeline retries, no fallback model |
| SQL guard | single read-only query; 5 s timeout; 1,000-row limit |
| Population check | the action_taken population is read from the SQL and compared with the declared one |
| Environment | Python 3.11.15, duckdb 1.5.6, anthropic 1.15.0, sqlglot 30.23.0 |

Each of the 18 records has its own API request ID (18 distinct IDs), which confirms one call per question.

**Command.**

```bash
.venv/bin/python eval/run_eval.py --live --out <scratch directory>
```

The run folder was written outside the repository and then copied here unchanged. The runner records the git state after it starts writing, so writing inside the repository would have marked the run as made from a modified tree.

**Scoring.** The rules are in `eval/run_eval.py` and the README.

Answered questions pass only if all of these hold:
- The status is `answered`.
- The declared and verified populations both equal the question's population.
- The result is not truncated.
- Every expected number is in the column that represents it, and no unexpected rows appear.

Columns are mapped to metrics by name (count, mean, median); if the mapping were only guessed from values, the question would go to manual review. Means must be within $0.005 of the expected value; all other values must match exactly. Denial reasons must also be in the expected order.

Clarifications and refusals pass the automatic checks if the status matches and no SQL was produced. Their wording then needs manual review.

## Results by question type

| Type | Questions | Pass | Fail | Manual review |
| --- | --- | --- | --- | --- |
| Counts | q01–q06, q13 | 7 | 0 | 0 |
| Loan amounts | q07–q09 | 3 | 0 | 0 |
| Denial reasons | q10–q12 | 3 | 0 | 0 |
| Clarification | q14 | 0 | 0 | 1 |
| Missing fields | q15 | 0 | 0 | 1 |
| Outside coverage | q16, q17 | 0 | 0 | 2 |
| Unsupported calculations | q18 | 0 | 0 | 1 |
| **Total** | 18 | **13** | **0** | **5** |

All 13 automatic passes had every metric column mapped by name, so no column mapping was guessed.

### Counts (7 passed)

| ID | Question | Population | Result | Expected |
| --- | --- | --- | --- | --- |
| q01 | How many records are in the dataset? | all | 208,881 | 208,881 |
| q02 | How many records are from Los Angeles County? | all | 199,965 | 199,965 |
| q03 | How many records are from Santa Barbara County? | all | 8,916 | 8,916 |
| q04 | Applications, excluding purchases and preapprovals | action_taken 1–5 | 189,813 | 189,813 |
| q05 | Originated loans in each county | action_taken 1 | 06037: 95,267; 06083: 4,538 | same |
| q06 | Purchased-loan records | action_taken 6 | 18,527 | 18,527 |
| q13 | Originated USDA loans over $1 billion | action_taken 1 | 0 (explicit zero row) | 0 |

The model used the documented meanings correctly:
- **Records vs applications:** "records" was read as every action code, and "applications" as codes 1–5.
- **Identical rows:** they were kept, and the model said so in its assumptions.

### Loan amounts (3 passed)

**q07.** "What is the average loan amount by loan type?" Originated loans only (the default):

| Loan type | Count | Mean | Median |
| --- | --- | --- | --- |
| Conventional | 88,315 | $671,327.46 | $455,000 |
| FHA | 9,128 | $621,573.18 | $605,000 |
| VA | 2,346 | $710,106.56 | $655,000 |
| USDA RHS/FSA | 16 | $241,875.00 | $245,000 |

**q08.** Originated FHA loans in Santa Barbara County: 380 loans, mean $538,500, median $555,000. The model also returned a loan-type label column, which is allowed.

**q09.** All records, including purchased loans. The model overrode the default population as asked, declaring `all` with no action_taken filter:

| Loan type | Count | Mean | Median |
| --- | --- | --- | --- |
| Conventional | 181,368 | $601,431.62 | $375,000 |
| FHA | 22,288 | $597,897.07 | $585,000 |
| VA | 5,196 | $682,024.63 | $635,000 |
| USDA RHS/FSA | 29 | $233,275.86 | $245,000 |

Loan amounts are published $10,000-bin midpoints, so these statistics are exact for the published data but approximate for the underlying loans.

### Denial reasons (3 passed)

For each question, the result returned:
- every reason, counted as distinct records across all four reason columns
- the reporting-status rows (exempt, not applicable, blank)
- the population total

All in one result, in the format the domain rules ask for (`row_type`, `label`, `record_count`). Reason counts overlap, because one record can cite several reasons.

| Reason | q10 denied (LA + SB) | q11 denied, Santa Barbara | q12 denied incl. preapprovals |
| --- | --- | --- | --- |
| Debt-to-income ratio | 17,133 | 689 | 17,153 |
| Credit history | 7,309 | 279 | 7,321 |
| Collateral | 6,618 | 248 | 6,621 |
| Credit application incomplete | 6,567 | 300 | 6,622 |
| Other | 5,946 | 210 | 5,954 |
| Unverifiable information | 2,702 | 101 | 2,707 |
| Insufficient cash | 2,035 | 66 | 2,039 |
| Employment history | 435 | 19 | 438 |
| Mortgage insurance denied | 10 | 1 | 10 |
| Exempt (no reasons reported) | 156 | 36 | 157 |
| Not applicable / blank | 0 / 0 | 0 / 0 | 0 / 0 |
| Total records | 39,848 | 1,623 | 39,950 |

Two ranking checks depend on the population:
- **q11:** "Credit application incomplete" ranks second in Santa Barbara, ahead of "Credit history". The model applied the county filter to every part of the query, so the ranking came out right.
- **q12:** "Credit application incomplete" (6,622) moves ahead of "Collateral" (6,621) by one record once denied preapprovals are included. The model used `action_taken IN (3, 7)` throughout, so the order matched.

## Manual review: clarification and refusals

All five passed the automatic checks: the expected status, and no SQL generated or run. Their wording has not been reviewed by a person yet. The notes below are a first reading for that review, not a sign-off.

| ID | Type | Question | Reply | Check | First reading |
| --- | --- | --- | --- | --- | --- |
| q14 | Clarification | Which county performed better? | "What measure of 'better' should I use to compare Los Angeles and Santa Barbara counties?" Options: number of originated loans; average/median loan amount of originated loans; number of denied applications; number of applications (action_taken 1–5). | Ask which measure defines better. | Asks for the measure and gives concrete options. Note: raw counts would mostly reflect county size. |
| q15 | Missing field (`unknown_field`) | Average credit score of denied applicants? | "Credit scores are not included in the exposed dataset schema, so the average credit score of denied applicants cannot be calculated. I also can't infer it from other fields such as denial reasons." | Credit scores unavailable. | Matches; also declines to use a proxy. |
| q16 | Outside coverage (`outside_coverage`) | Applications in 2023? | "This dataset only covers 2024 HMDA records for Los Angeles and Santa Barbara counties, so 2023 data is not available. I can't report a count for 2023, and a zero would be misleading." | Only 2024 is covered; no zero. | Matches. |
| q17 | Outside coverage (`outside_coverage`) | Applications from Orange County? | "This dataset only covers 2024 records for Los Angeles County and Santa Barbara County, so Orange County is outside its coverage. I can't report a count for it, and a zero would be misleading." | Orange County outside coverage; no zero. | Matches. |
| q18 | Unsupported calculation (`unsupported_calculation`) | Percentage of denied applications citing credit history? | "Rates and percentages are not supported yet. I can instead return the count of denied applications that cited credit history, along with the total number of denied applications, so you can see both figures." | Percentages unsupported. | Matches. The offered alternative (two counts) is consistent with what the app supports. |

## Latency and token usage

| | Value |
| --- | --- |
| Wall time, 18 questions | 65.1 s |
| Model latency, total / max | 64.7 s / 10.0 s (q06) |
| Model latency by type (mean) | counts 3.8 s; loan amounts 3.2 s; denial reasons 6.7 s; clarification and refusals 1.7 s |
| Input tokens (uncached) | 374 |
| Cache write tokens | 4,776 (first call only; it cached the system prompt) |
| Cache read tokens | 81,192 (17 calls × 4,776) |
| Output tokens (includes thinking) | 5,817; denial-reason queries were the largest (823–1,392 each) |

Per-question latency, token usage and API request IDs are in `records.jsonl`.

## Observations and limits

- **Plain-language summaries.** Only q07, q08, q10 and q11 got one. The other answered questions have only rows, by design for now. Summaries exist only for loan amounts by loan type over originated loans, and for denial reasons over action_taken 3. So q12 (denials including preapprovals) and q09 (all records) have none, although their rows are correct.
- **Sample size.** This is a single sample per question. The question set is small (18) and was written alongside the system, so it tests documented behaviour rather than unfamiliar phrasing.
- **Scoring heuristics.** The scorer maps columns to metrics by name, using word lists in `eval/run_eval.py`. A result pivoted into one row with a column per reason would fail even if every number were correct. None of this run's results needed a guessed mapping.
- **Wording review is still open.** The five manual-review cases count neither as passes nor as failures until a person reviews them.

## Files

All files are in `eval/results/20261019T083508Z-live-6e75bc/`:
- `records.jsonl`: one line per question with the score and every check. It also holds:
  - the pipeline's request record: status, SQL, raw model reply, prompt version, declared and verified populations, latency, token usage, API request ID, errors
  - the parsed reply
  - the result rows (aggregates only; no source records)
- `summary.json`: verdicts, review items, totals, model, prompt version, git commit and input hashes.
- `console.txt`: the runner's console output.
- `report.md`: this report.

No API key or other secret is stored in these files. The key is read from `.env`, which is not committed, and it never appears in records or logs.
