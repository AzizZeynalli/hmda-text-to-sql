# Design decisions

These are the main decisions I made while planning, why I made them, and
what I'm still unsure about. I'll keep updating this file as I build.

## Database: DuckDB

I went with DuckDB. The data is one static CSV (208,881 rows) and the app
only needs to read it, so I didn't need a database server. DuckDB runs inside
the Python process, and reviewers only need `pip install duckdb`.

What I considered:
- PostgreSQL: it has things I'd want in a real deployment, like read-only
  roles and server-side query timeouts. But it means running a server and
  loading the data into it, which felt like too much setup for a single-user
  tool.
- SQLite: also easy to set up, and it could handle this data. Many numeric
  columns mix numbers with text like `NA`, `Exempt`, or ranges like
  `30%-<36%`, so with SQLite I'd need `STRICT` tables and explicit cleaning.
  But I need that cleaning step with DuckDB too. I picked DuckDB because it
  fits the workload better: it's built for analytical queries and has
  built-in median and percentile functions, which I need (see data findings
  below).

One risk I found with DuckDB: it can read files and load extensions from SQL
(`read_csv`, `COPY`, `ATTACH`, `INSTALL`), even on a read-only connection. 
The query connection disables external access, and the validator restricts statements, tables and functions.

If this were deployed for a real customer, I'd point the same pipeline at
their database (e.g. Postgres or Snowflake) and add database permissions
alongside the application's validation. Permissions can block dangerous
queries, but they can't check whether a query answers the right question.

Choosing DuckDB doesn't solve data cleaning or query validation. I still
have to check that each query actually answers the question that was asked.

## Data findings that affect answers

I profiled the full dataset before choosing the architecture. The full
report is in `docs/data-profile.txt`. The findings that matter most:

- Loan amounts are rounded. Every `loan_amount` ends in 5,000, which
  matches the public HMDA rule of rounding to the midpoint of a $10,000
  range. So averages are approximate, and I should mention that in answers.
- Loan amounts have big outliers. The median is $425,000 but the max is
  $438,005,000. An average alone could be misleading, so I plan to show the
  median next to the mean.
- Missing values depend on the column. Some columns use `NA`, some
  `Exempt`, some the code `1111`, and some are just blank. I can't use one
  global rule.
- `income = 1111` is a real value, not a missing marker. The 2024 filing
  guide only allows a number or `NA` for income. The 6 rows with 1111 look
  like normal incomes of $1,111,000, so I keep them as numbers.
- Denial reasons are spread over four columns. Using only
  `denial_reason-1` would undercount reasons. Codes `10` (not applicable) and
  `1111` (exempt) are not real reasons and shouldn't be counted as ones.

## Keeping the source data

I keep all 208,881 rows, including 343 extra copies of identical rows. The
public data has no application ID, so I can't tell whether these are real
separate applications that happen to look the same or actual duplicates.
Removing them would be a guess.

The original CSV stays unchanged. Cleaning happens when loading into DuckDB,
using column-specific rules based on the HMDA documentation. The dataset is
not committed to the repo.

## Query approach: text-to-SQL

The model turns the question into SQL, my code validates it, and then DuckDB
runs it.

What I considered:
- Generating pandas code: more flexible, but running generated Python is
  much harder to make safe. SQL can be parsed and checked before it runs.
- Only predefined queries: very safe, but the app could only answer
  questions I thought of in advance. The assignment wants open-ended
  questions.

Text-to-SQL seemed like the best balance. It's flexible, it can be validated,
and it's easy to show the user the exact query behind each answer.

I'm not rejecting defined metrics. Metric definitions and default
populations are documented in the backend context files. What I rejected
is limiting the whole app to predefined queries. Rates and percentages
are deferred for now.

## Frontend and backend: React + FastAPI

I'm using React because I already have experience with it, plus a small
FastAPI backend for the database and LLM calls.

I considered Streamlit. It would be faster to build and easier for reviewers
to run, since everything would be Python. The cost of choosing React is that
reviewers need Node and a frontend build step. To keep that manageable,
FastAPI will serve the built frontend, and the README will have clear setup
and startup steps.

All the domain logic stays in the backend: metric definitions, code labels,
validation, and caveats. React only displays things. The API key also stays
on the backend.

## Shared Python pipeline

The question-to-result pipeline is a plain Python module that doesn't
depend on FastAPI or React. The API and the evaluation script will both call
it.

This way the evaluation will test the same logic the app uses. I still need to
test the API and UI separately.

## LLM: Claude Sonnet 5.5 (`claude-sonnet-5-5`)

I'm starting with Claude Sonnet 5.5 through the Anthropic API. I chose a
hosted model so nobody has to run a model locally, and a mid-tier model
because it should be good at SQL and structured JSON output without the cost
of a top-tier model. I'll start with Sonnet and test whether it meets the
accuracy requirements before considering a more expensive model.

What I considered:
- Open-source text-to-SQL models like Snowflake's Arctic-Text2SQL-R1. They
  are designed only to generate SQL, but my pipeline also needs the model to
  decide whether a question is answerable and to return structured
  responses. They'd also need a GPU or extra local setup.

The model call will sit behind one small function, so switching models
should mostly mean changing that function, though a new model may also need
prompt or schema changes. I'll revisit the choice after running the
evaluation and comparing correctness, speed, and cost. Reviewers add their own API key in a
`.env` file (an `.env.example` is included).

The model returns SQL or a clarification/refusal response. Numerical findings come from executed query results. Every number shown to the user will come from
the executed query result, not from the model's text. Also, SQL that runs
without errors can still answer the wrong question, which is why the
evaluation checks results and not just whether the query ran.

## Initial scope

I'm starting with the two examples from the assignment:
- Main denial reasons
- Average loan amount by loan type

Denial-reason questions have to use all four reason columns. I won't
silently drop records or outliers. If a choice affects the answer, the
answer should say so.

I'll add more question types once these two work end to end.

## Evaluation

I'll write a small set of test questions with expected results that I check
myself, without using the tool. It will also include ambiguous and
unanswerable questions, where the expected result is a behavior (for example,
asking a clarifying question or explaining why it can't answer).

I'll measure whether results are correct, not just whether the SQL was valid
or ran. I'll write up the failures and limitations too.

## LLM pipeline and validation

Each request makes one model call and returns a structured SQL,
clarification or refusal response. Automatic retries are deferred so
the first version's failures are visible and easier to evaluate.

Generated SQL passes through the SQL guard and a narrow population
check before execution. If the population cannot be verified, the
request stops rather than guessing.

The default populations are:
- Loan amount statistics: originated loans, action_taken = 1.
- Denial reasons: denied applications, action_taken = 3.

Offline tests use a fake model and need no API key. Both assignment
examples have also matched the independent references in live
development checks. The initial denial-query failure and manual
rerun are documented in docs/llm-smoke-tests.md.

See docs/sql-guard.md for validation rules, configurable execution
limits and their limitations.

## API: concurrency limit

The MVP is for a single user, but the API still limits how many questions are processed at once
(default 2, set with `--max-concurrent-requests` or `HMDA_MAX_CONCURRENT_REQUESTS`). Each question
is a paid model call plus a DuckDB query, and concurrent queries share one database instance's
memory and thread settings, so the limit controls simultaneous paid model calls and database load. A request over
the limit is rejected straight away with HTTP 503 and `Retry-After` rather than queued: a queued
request would still cost money later, and the user can simply ask again.

The limit counts whole requests, not just queries. It is per process and is not a rate limit;
if this were shared, I'd add per-client rate limits and a spending cap on the API key.

Every pipeline outcome (answered, clarification, refusal, rejected SQL, model error) is returned
with HTTP 200 and its status in the body, because the UI shows each one. The API only converts the
pipeline result to JSON; statuses, population checks and summaries stay in the pipeline. The
server listens on 127.0.0.1 by default, since anyone who can reach it can spend the API key.

## Still open

- Plain-language answers and user-facing caveats
- Additional evaluation questions and expected results
- Whether to support rates and percentages, and their denominators