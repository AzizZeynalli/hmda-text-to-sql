# Evaluation run: Claude Haiku 5.5, 18 questions

Run `20261020T090609Z-live-274214`, 2026-10-20 09:06 UTC.

**Result: 13 numerical passes, 0 failures, and 5 clarification/refusal responses manually reviewed and accepted, including a wording note on q17.**

The original automated results remain 13 `pass` and 5 `review`. Manual decisions are recorded separately.

| Verdict | Questions |
| --- | --- |
| Pass (scored automatically) | 13: q01–q13 |
| Fail | 0 |
| Manual review completed | 5: q14–q18, all accepted; see [manual-review.md](manual-review.md) |

This is one run with one sample per question, on the same frozen question set as the Sonnet run `20261019T083508Z-live-6e75bc`. The comparison is in `docs/model-comparison.md`.

## Setup

**Frozen inputs.** The question and expected-result files were not edited. Their hashes were recorded in `freeze.json` before the run and were unchanged afterwards.

| Item | Value |
| --- | --- |
| Git commit at execution | `3413d7b39ed8` ("added optional Haiku 5.5 client for evaluation"), no uncommitted changes |
| Prompt version | `9f953ba414f8`, the same as both Sonnet runs |
| Questions | `eval/questions.json`, SHA-256 `a09c9913e34e…` (the same as the Sonnet run) |
| Expected results | `eval/expected_results.json`, SHA-256 `c05591f651bb…` (the same as the Sonnet run) |
| Dataset | `data/raw/county_06037-06083.csv` (208,881 rows), SHA-256 `13a8440eea7b…` |

Checks:

- **Before the run:** the offline test suite passed (405 tests), and the input hashes matched the Sonnet run's.
- **After both Haiku runs:** `eval/compute_expected.py` confirmed that q01–q13 still match values computed directly from the CSV. The input hashes were unchanged between the freeze and that check, so it applies to the inputs this run used.

**Code changes since the Sonnet run.** The prompt, SQL guard, population check, request settings and scoring are the same as at Sonnet's commit `7f98e564bdd6`. Three things differ:

- `backend/model_client.py` gained the Haiku model ID as an evaluation option. Only the model ID in the request changes.
- `eval/run_eval.py` gained CLI options (`--questions`, `--expected`, `--model`) and the input file names in `summary.json`.
- `backend/answer_text.py` and `backend/pipeline.py` write code-generated summaries for more result shapes, such as counts and denied preapprovals. These summaries are not scored.

As a result, this run has an `answer_text` for every answered question, while the Sonnet run has one for only q07, q08, q10 and q11.

### Source commit note

The saved runs record commit `3413d7b`, which contained the evaluation implementation used for these runs. I later reset the local commits to review and commit the changes myself. The original run metadata and outputs are preserved unchanged.

Replacement source commit: e154c5f9332e6f24c09be8cdd15fc7fc8d313652

### Model and pipeline

| Setting | Value |
| --- | --- |
| Model | `claude-haiku-5-5` via the Anthropic API |
| Effort / thinking | `medium` / adaptive |
| Output format | structured JSON (SQL, clarification or refusal) |
| Max tokens / API timeout | 16,000 / 120 s |
| Calls per question | exactly 1: SDK retries off (`max_retries=0`), no pipeline retries, no fallback model |
| SQL execution | accepted queries use a read-only connection with external access disabled, a 5 s query timeout and a 1,000-row return limit |
| Environment | Python 3.11.15, duckdb 1.5.6, anthropic 1.15.0, sqlglot 30.23.0 |

Both models received the same effort and thinking settings. This does not establish equal reasoning effort across models.

The 18 records have 18 distinct API request IDs, and every reply ended normally (`end_turn`). Within this run, there were no safety-classifier refusals (`stop_reason: refusal`), model errors, rejected SQL, execution failures or population mismatches.

### Command

```bash
.venv/bin/python eval/run_eval.py --live --model haiku --out <scratch-directory>
```

`<scratch-directory>` represents the temporary output location used for the run.

The original run output was written outside the repository and copied here unchanged. `console.txt` is the runner's console output, and `freeze.json` holds the pre-run hashes. `report.md` and `manual-review.md` were added afterwards.

## Numerical results

All 13 numerical questions matched the independent expectations under the scorer's comparison rules. Counts and medians must match exactly; means use the stated tolerance.

The scored counts, means and medians also match those from the Sonnet main run. Some labels and helper columns differ. Every metric column was mapped by name, so no mapping was guessed.

| ID | Question | Population | Result | Verdict |
| --- | --- | --- | --- | --- |
| q01 | Records in the dataset | all | 208,881 | Pass |
| q02 | Records from Los Angeles County | all | 199,965 | Pass |
| q03 | Records from Santa Barbara County | all | 8,916 | Pass |
| q04 | Applications, excluding purchases and preapprovals | 1–5 | 189,813 | Pass |
| q05 | Originated loans by county | 1 | LA 95,267; SB 4,538 | Pass |
| q06 | Purchased-loan records | 6 | 18,527 | Pass |
| q07 | Average loan amount by loan type | 1 | mean, median and count for 4 types | Pass |
| q08 | Average originated FHA amount, Santa Barbara | 1 | mean $538,500, median $555,000, 380 loans | Pass |
| q09 | Average loan amount by loan type, all records | all | mean, median and count for 4 types | Pass |
| q10 | Main denial reasons | 3 | 9 reasons, 3 reporting statuses, total 39,848 | Pass |
| q11 | Main denial reasons, Santa Barbara | 3 | 9 reasons, 3 reporting statuses, total 1,623 | Pass |
| q12 | Main denial reasons, including denied preapprovals | 3, 7 | 9 reasons, 3 reporting statuses, total 39,950 | Pass |
| q13 | Originated USDA loans over $1 billion | 1 | 0 | Pass |

SQL differences preserve the scored numerical results but change some labels and helper columns:

- **q05:** labels counties by name with a `CASE` expression, where Sonnet returned the FIPS codes.
- **q10:** adds a `sort_key` helper column (the negated count) for ordering. The scorer treats it as a sort helper, not a metric.
- **q11, q12:** wraps the `UNION` in a subquery or CTE, so only `row_type`, `label` and `record_count` are returned.
- **q10, q12:** uses different labels for the total row. The reason labels, reason order and counts match Sonnet's results.

## Behaviour cases: manual review

All five passed the automatic checks: the expected status (`clarification` for q14, `refused` for q15–q18), with no SQL produced or run. Refusal reasons are not scored automatically. The four refusals used the same reason categories as Sonnet's responses.

I manually reviewed all five responses and accepted them, with a wording note on q17. That response correctly identifies Orange County as outside coverage and returns no count, but “Orange County is outside coverage” would be clearer than “it has no Orange County records.”

See [manual-review.md](manual-review.md) for the quoted replies and individual decisions. The original automated verdicts remain unchanged as `review`.

## Latency and token usage

| Metric | Value |
| --- | --- |
| Wall time, 18 questions | 73.4 s |
| Model latency, total / median / max | 73.1 s / 2.68 s / 13.80 s (q10) |
| Input tokens (uncached) | 374 |
| Cache write tokens | 4,776 (first call: the system prompt) |
| Cache read tokens | 81,192 (17 calls × 4,776) |
| Output tokens (includes thinking) | 14,290 |
| Estimated cost using the recorded list prices | $0.0086 |

The estimate uses the prices recorded for this comparison, per million tokens: $0.10 for input, $0.125 for 5-minute cache writes, $0.01 for cache reads and $0.50 for output. It is an estimate, not a billing figure. Pricing details are documented in `docs/model-comparison.md`.

Per-question latency, token usage and API request IDs are in `records.jsonl`.

## Limits

- **Single sample:** one run per question; repeated runs could differ. This run does not measure run-to-run reliability.
- **Development set:** the questions were developed alongside the system, and the prompt was revised after Sonnet smoke tests. This is not a held-out benchmark.
- **Different times:** this run happened about 24.5 hours after the Sonnet run (2026-10-20 09:06 UTC vs 2026-10-19 08:35 UTC). Service conditions may affect latency, so the comparison does not isolate model speed.
- **Scoring scope:** numerical scoring checks returned values and populations. It does not score the written summaries or prove correctness for other questions.
- **Failure scope:** the zero-failure result applies to this frozen run. It does not replace or erase failures recorded during other development and demo requests.

## Files

- `records.jsonl`: one line per question with the score, every check, the pipeline's request record (status, SQL, raw reply, prompt version, populations, latency, token usage, API request ID, errors), the parsed reply and the result rows (aggregates only).
- `summary.json`: original automated verdicts, review items, totals, model, prompt version, git state and input hashes.
- `freeze.json`: input and dataset hashes recorded before the run.
- `console.txt`: the runner's console output.
- `manual-review.md`: the behaviour-case replies and completed manual decisions.
- `report.md`: this report.

No API key or other secret is stored here.