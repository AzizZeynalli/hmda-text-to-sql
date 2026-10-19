# SQL guard

`backend/sql_guard.py` validates and runs one generated SQL query. It has two complementary layers:
each covers gaps in the other, and together they reduce the risk from generated SQL. Neither is a
guarantee against every dangerous query. Tests: `tests/test_sql_guard.py`.

## Layer 1: the database connection

Every query runs on a new connection opened with:

| Setting | Value | Why |
|---|---|---|
| `read_only` | true | No writes to the database |
| `enable_external_access` | false | No file or network access by queries: blocks `read_csv`, `'file.csv'` as a table, `COPY`, `ATTACH`, `glob`, `INSTALL`, and file reads during parsing. DuckDB's own internal temporary (spill) files are still allowed |
| `autoload_known_extensions`, `autoinstall_known_extensions` | false | No extensions loaded or downloaded on demand (both default to true) |
| `allow_community_extensions` | false | No third-party extensions |
| `memory_limit` | 1GB | Resource control for DuckDB's memory use (not a hard process limit) |
| `threads` | 4 | Resource control for DuckDB's worker threads (not a hard CPU limit) |
| `max_temp_directory_size` | 1GB | Limit for the temporary files DuckDB writes when a query exceeds `memory_limit`; applied, but enforcement is unverified (see below) |
| `lock_configuration` | true | No query can change any of the above |

The database file contains only the approved tables: `applications`, `denial_reasons`,
`loan_type_labels`, `action_taken_labels` and `denial_reason_labels`. The build script verifies this
after building, and `SqlGuard` refuses to start if the file contains anything else.

Read-only mode alone is not enough: it does not stop file reads, extension loading or metadata
queries. The tests run hostile SQL directly on this connection, bypassing the validator, to check
that it blocks those statements without the validator's help. It does not block everything the
validator does: for example, it still allows metadata queries such as `PRAGMA database_list` and
functions such as `current_setting`.

## Layer 2: the validator

`SqlGuard.validate(sql)` accepts a query only if all of the following hold. Each failure has a
stable category for the model to retry against.

1. **Not empty** (`empty`).
2. **Parses with sqlglot** (DuckDB dialect); anything it cannot parse is rejected (`parse_error`).
3. **Exactly one statement** (`multiple_statements`), and it is a query: SELECT, WITH ... SELECT
   or a set operation (`not_select`).
4. **DuckDB's own parser agrees**: one statement of type SELECT. This runs on the restricted
   connection, because DuckDB reads files while parsing some statements (for example
   `IMPORT DATABASE`). DuckDB reports `PRAGMA`, `DESCRIBE`, `SUMMARIZE` and `SHOW` as SELECT, so
   this check backs up step 3 but cannot replace it.
5. **Only approved tables, by plain name** (`table_not_allowed`, `qualified_name`). Names are
   compared case-insensitively, as DuckDB does. A CTE name is accepted only where it is in scope:
   in the body of the query that defines it (including that query's subqueries), and in later CTEs
   of the same `WITH` list (or its own definition, if `RECURSIVE`). The same name used anywhere
   else must be an approved table.
6. **No table functions** (`table_function`): `read_csv`, `query()`, `range()`, `duckdb_tables()`,
   `LATERAL` and similar.
7. **Only allowlisted functions** (`function_not_allowed`). The list in `ALLOWED_FUNCTIONS` covers
   aggregates, window functions, conditionals, casts, rounding and a few text functions. Anything
   else is rejected, even if it is harmless (for example `md5`): a function is not assumed safe
   just because it is not known to be dangerous. Extend the list deliberately. sqlglot models
   the boolean operators `AND` and `OR` as functions, so they are on the list too; `EXISTS` is
   not. Where `action_taken` filters may appear is a separate check in the question pipeline,
   not part of the guard.
8. **Every column exists** (`unknown_column`), checked with sqlglot's qualifier against the live
   schema. The message names the missing column, so the model can correct it.

The validated query keeps the original SQL text (what runs and what the user sees) and the
qualified parse tree (for later checks, such as deriving caveats from the SQL's filters).

## Running a query

`SqlGuard.run(validated)` accepts only a `ValidatedQuery`. It opens a fresh connection, starts a
timer that interrupts the query after `timeout_seconds` (default 5), fetches at most
`max_rows + 1` rows (default 1,000), and returns columns, rows, `truncated` and elapsed time.

- If the query produced more than `max_rows` rows, the first `max_rows` are returned and
  `truncated` is true. Results are never cut silently.
- The SQL is not rewritten to add a limit, so the query's own `ORDER BY` decides which rows are
  returned.
- Errors return a category (`timeout`, `execution_error`) and the first line of DuckDB's message,
  with filesystem paths removed.

Limits are configurable with `Limits(timeout_seconds=..., max_rows=..., memory_limit=..., threads=...,
max_temp_directory_size=...)`.

## Limits of the resource controls

These are known gaps, not bugs. They are acceptable for a single-user local tool, but would need
work before a multi-user deployment.

- **The timeout is cooperative.** DuckDB stops at its next interrupt check, so a query can run
  slightly past the limit (about 0.5 s observed for a 0.5 s timeout). The timeout does not cover
  Python-side work after the rows are fetched.
- **Memory and thread settings are resource controls, not hard limits.** They guide DuckDB's own
  memory and worker-thread use; they do not cap the Python process, and the memory limit does not
  track every allocation. DuckDB shares one database instance between connections to the same file
  in one process, so concurrent queries share the 1 GB and 4 threads. Opening the same file
  elsewhere in the process with different settings fails.
- **Queries can spill to disk.** A query that exceeds `memory_limit` can write temporary files to
  a directory next to the database (`data/hmda.duckdb.tmp`). Disabling external access blocks
  files that a query names, not DuckDB's own internal temporary files, so spilling still happens:
  in a test with a 50 MB memory limit, one sort wrote about 350 MB of temporary files.
  `max_temp_directory_size` is set to 1 GB by default (DuckDB's own default allows up to 90% of
  free disk space), and the tests check it is applied. Whether DuckDB enforces it is unverified:
  in one experiment with DuckDB 1.5.6, a sort still wrote about 355 MB of temporary files with the
  setting at 10 MB (DuckDB's own `duckdb_temporary_files()` reported 342-350 MB) and finished
  without an error. We have not investigated why, so do not rely on it as a cap. To reproduce:
  `.venv/bin/python scripts/repro_temp_dir_limit.py --cap 10MB` (it uses a throwaway database in a
  temporary directory, not the project data).
- **The timeout does not cap disk usage.** It limits how long a query runs, not how much it
  writes. The sort above wrote about 355 MB of temporary files in about 0.5 s, well within the
  default 5-second timeout.
- **The row limit caps rows returned, not rows computed.** A query still computes its full result,
  bounded only by the timeout and the resource controls, before rows are fetched. The number of
  columns and the size of each value are not capped.
- **Allowed operations can still be expensive.** A join without a condition, a median over a large
  group, or a recursive CTE without a stopping condition passes validation; only the timeout and
  the resource controls bound it.
- **Two parsers.** sqlglot validates the query, but DuckDB executes the original text. If the two
  ever interpret a query differently, layer 1 still applies, but it does not block everything the
  validator does. Anything sqlglot cannot parse is rejected.
- **Concurrency is limited by the API, not the guard.** The guard itself does not cap how many
  queries run at once. The API (`backend/api.py`) allows a configurable number of questions in
  progress at once (default 2) and rejects the rest with HTTP 503. The limit counts whole requests,
  so it covers the model call as well as the query. It applies to one server process only, and
  there is no per-client rate limit; `scripts/ask.py` and the evaluation scripts are not limited.
- **Not a security boundary against local access.** The guard constrains generated SQL. It does
  not protect the database file from other processes or users on the machine.

## Population check

The population (the `action_taken` codes a query covers) is read from the validated SQL's qualified
parse tree by `backend/population.py`, not by the guard. See that module's docstring for the
supported filter shapes. Answer caveats built from it are not done yet.
