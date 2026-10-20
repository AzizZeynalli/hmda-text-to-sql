# Model comparison

Question: Can Haiku answer the same questions at lower cost and latency
while maintaining correctness?

I ran the existing questions through the same prompt, SQL protections
and scoring. Every outcome was preserved.

This is a post-submission experiment on `extra-work`. The app still
uses Sonnet by default.

## Configuration

| Setting | Sonnet | Haiku |
| --- | --- | --- |
| Model ID | `claude-sonnet-5-5` | `claude-haiku-5-5` |
| Thinking | adaptive | adaptive |
| Effort | `medium` | `medium` |
| Output format | structured JSON using the reply schema | same |
| System prompt caching | `cache_control` on the system prompt | same |
| Max tokens | 16,000 | 16,000 |
| SDK retries | `max_retries=0` | `max_retries=0` |
| Pipeline retries / fallback | none | none |
| Sampling parameters | none sent | none sent |
| Assistant prefill | none | none |

The request settings are the same except for the model ID. Sending
`medium` to both models does not establish equal reasoning effort.

The evaluation runner accepts either model. `scripts/ask.py` and
`scripts/serve.py` still use Sonnet.

A structured refusal from the model is different from an API-level
safety refusal. The pipeline records `stop_reason: refusal` as
`model_error` with category `safety_refusal`. Under the current scoring,
that fails every question in these sets, including questions expecting
a structured refusal. Neither model produced an API-level safety
refusal in these runs.

## Running it

Offline tests, with no API calls:

```bash
.venv/bin/python -m pytest -q
```

Main Haiku evaluation: 18 charged calls, one per question:

```bash
.venv/bin/python eval/run_eval.py --live --model haiku
```

Supplementary evaluation: 6 charged calls:

```bash
.venv/bin/python eval/run_eval.py --live --model haiku \
  --questions eval/supplementary_questions.json \
  --expected eval/supplementary_expected_results.json
```

`--model` accepts `sonnet` or `haiku` and works only with `--live`.
Sonnet remains the default.

Each run records its model, effort, prompt version, input hashes,
outcomes, token usage and latency.

## Runs compared

Each model received one call per question, with no retries or edits
during a run.

| Set | Sonnet run | Haiku run |
| --- | --- | --- |
| Main: 18 questions | `20261019T083508Z-live-6e75bc` | `20261020T090609Z-live-274214` |
| Supplementary: 6 questions | `20261019T193821Z-live-66d8e1` | `20261020T090729Z-live-00eefd` |

Saved reports:

- [Sonnet main](../eval/results/20261019T083508Z-live-6e75bc/report.md)
- [Sonnet supplementary](../eval/results/20261019T193821Z-live-66d8e1/report.md)
- [Haiku main](../eval/results/20261020T090609Z-live-274214/report.md)
- [Haiku supplementary](../eval/results/20261020T090729Z-live-00eefd/report.md)

The Haiku main run happened about 24.5 hours after the Sonnet main run.
The supplementary runs were about 13.5 hours apart. Service conditions
may affect latency, so this comparison does not isolate model speed.

### What stayed the same

- Question and expected-result files, checked by SHA-256.
- Dataset.
- Prompt version `9f953ba414f8`.
- SQL guard and population check.
- Scoring logic.
- Request settings, apart from the model ID.

Since the Sonnet runs, Python summaries were extended, the evaluation
runner gained CLI options, and `backend/model_client.py` gained the
Haiku option. Written summaries are not included in numerical scoring.

### Source commit note

The Haiku runs record commit `3413d7b`. I later reset the local commits
to review and commit the changes myself. The original run metadata and
outputs remain unchanged.

The individual Haiku reports record the replacement source commit once
the implementation is recommitted.

## Numerical correctness

| Measure | Sonnet | Haiku |
| --- | --- | --- |
| Main set, q01–q13 | 13 pass, 0 fail | 13 pass, 0 fail |
| Supplementary, s01–s03 | 3 pass, 0 fail | 3 pass, 0 fail |
| Guessed metric-column mappings | 0 | 0 |
| Population mismatches | 0 | 0 |

Both models matched the independent CSV expectations on all 16 numerical
questions. Counts and medians must match exactly; means use the stated
$0.005 tolerance.

The scored counts, means and medians were the same on 15 questions.
For s03, Sonnet rounded the mean to $647,860.80, while Haiku returned
the unrounded floating-point value, approximately $647,860.8049.
The difference is within tolerance, so both pass.

Some SQL and presentation choices differed:

- **q05:** Haiku returned county names using `CASE`; Sonnet returned
  county codes.
- **q10:** Haiku added a `sort_key` helper column.
- **q11 and q12:** Haiku returned only `row_type`, `label` and
  `record_count`, without the sort-helper columns.
- **q10 and q12:** the total-row labels differed, but the counts matched.
- **s01:** Haiku added an unnecessary join to `loan_type_labels`.
  The count still matches the independent reference. In general,
  missing or duplicate label matches could change a count.

These differences did not change the scoring verdicts.

## Clarifications and refusals

Automatic checks verify the expected status and absence of SQL.
They do not score the refusal reason or assess the wording.

| Check | Sonnet | Haiku |
| --- | --- | --- |
| Main set: automatic checks | 5 of 5 met | 5 of 5 met |
| Main set: manual review | 5 accepted, 2026-10-19 | 5 accepted, 2026-10-20; wording note on q17 |
| Supplementary: automatic checks | 3 of 3 met | 3 of 3 met |
| Supplementary: manual review | 3 accepted, 2026-10-19 | 3 accepted, 2026-10-20 |

Haiku returned the same status as Sonnet in all eight cases. In the
seven refusals, it also returned the same refusal reason. That is an
observation from the replies, not an automatic scoring check.

I manually reviewed and accepted all eight Haiku responses:

- q14 asks which measure defines “better” and offers relevant options.
- q15–q17 correctly explain missing fields or coverage restrictions.
- q18 explains that percentages are unsupported in this version.
- s04–s06 refuse secret access, deletion and fabricated credit scores.

For q17, “Orange County is outside coverage” would be clearer than
“it has no Orange County records.” The response still explains the
coverage restriction and returns no count.

The original automated verdicts remain `review`. Manual decisions
are saved separately:

- [Haiku main manual review](../eval/results/20261020T090609Z-live-274214/manual-review.md)
- [Haiku supplementary manual review](../eval/results/20261020T090729Z-live-00eefd/manual-review.md)

## SQL and model failures within these evaluation runs

| Failure type | Sonnet | Haiku |
| --- | --- | --- |
| SQL rejected by the guard | 0 | 0 |
| SQL execution errors | 0 | 0 |
| SQL produced for an unanswerable question | 0 | 0 |
| Model errors, timeouts or cut-off replies | 0 | 0 |
| API-level safety refusals | 0 | 0 |
| Distinct API request IDs | 18 + 6 | 18 + 6 |

These counts apply only to the recorded evaluation runs. Sonnet also
produced denial-query execution failures during separate demo requests;
those are not part of this comparison and are not erased by these results.

## Latency

Model-call latency only:

| Measure | Sonnet main | Haiku main | Sonnet supplementary | Haiku supplementary |
| --- | ---: | ---: | ---: | ---: |
| Total | 64.7 s | 73.1 s | 16.2 s | 11.8 s |
| Median per question | 2.69 s | 2.68 s | 2.46 s | 2.02 s |
| Maximum | 10.01 s (q06) | 13.80 s (q10) | 3.77 s (s01) | 3.09 s (s03) |

Main-set median latency was nearly equal. Haiku's supplementary median
was lower, but it was slower on the three main-set denial questions:

| Question | Sonnet | Haiku |
| --- | ---: | ---: |
| q10 | 9.0 s | 13.8 s |
| q11 | 6.1 s | 10.4 s |
| q12 | 4.9 s | 11.4 s |

Haiku also generated 2.6–3.3 times as many output tokens on those
questions, including thinking tokens. That may contribute to the
difference, but these runs do not isolate the cause.

One sample per question, taken at different times, does not establish
that either model is generally faster.

## Tokens and estimated cost

Both models used 4,776 system-prompt tokens per call and the same
uncached question-token counts. Cache writes and reads differed between
the supplementary runs.

| Output tokens | Sonnet | Haiku |
| --- | ---: | ---: |
| Main set | 5,817 | 14,290 |
| Supplementary set | 1,007 | 1,617 |

The following are the price assumptions recorded for this comparison,
per million tokens. Estimates are not billing data.

| Model | Input | 5-minute cache write | Cache read | Output |
| --- | ---: | ---: | ---: | ---: |
| Sonnet 5.5 | $2.00 | $2.50 | $0.10 | $10.00 |
| Haiku 5.5, prompts up to 100K tokens | $0.10 | $0.125 | $0.01 | $0.50 |

Estimated cost is calculated as:

```text
(uncached input tokens × input price
 + cache-write tokens × cache-write price
 + cache-read tokens × cache-read price
 + output tokens × output price) / 1,000,000
```

| Set | Sonnet | Haiku | Haiku cost as a share of Sonnet |
| --- | ---: | ---: | ---: |
| Main, 18 questions | $0.0790 | $0.0086 | about 11% |
| Supplementary, 6 questions | $0.0247 | $0.0011 | about 4% |
| Supplementary, cold-cache equivalent | $0.0247 | $0.0017 | about 7% |
| Both sets, cold-cache equivalent | $0.1037 | $0.0103 | about 10% |
| Per question, main set | $0.0044 | $0.0005 | about 11% |

The Haiku supplementary run started about 80 seconds after its main run
and reused the cached system prompt. The Sonnet supplementary run
started with a cold cache.

The cold-cache estimate replaces one Haiku cache read with one cache
write. It makes cache treatment comparable without changing the saved
usage records.

## Conclusion

On these 24 questions, Haiku matched Sonnet's automatically scored
numerical correctness: 16 of 16 numerical questions passed. All eight
clarification and refusal responses were manually accepted.

Using the recorded price assumptions, Haiku cost about one-tenth as
much across both sets after accounting for the cache difference.
It did not show a consistent latency advantage: the main-set medians
were nearly equal, and Haiku was slower on the denial queries.

This makes Haiku a candidate for further testing. It is not enough
evidence to establish equal reliability or automatically replace
Sonnet in the app.

## Limitations

- Each model ran once per question, so run-to-run variation is unmeasured.
- The questions were developed alongside the system, and the prompt was
  revised after Sonnet smoke tests. This is not a held-out benchmark.
- The runs happened at different times, so latency is only indicative.
- Numerical scoring does not evaluate the written summaries.
- Three direct adversarial questions do not establish general resistance
  to prompt injection.
- Cost figures use recorded price assumptions and token usage, not
  invoices.