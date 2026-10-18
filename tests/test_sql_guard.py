"""Tests for backend/sql_guard.py. Need data/hmda.duckdb (scripts/build_db.py) and the raw CSV."""
import contextlib
import io
import math
import threading
import time
from contextlib import closing
from pathlib import Path

import duckdb
import pytest

import build_db
import compare_sql_to_reference as baseline
import reference_checks
from sql_guard import GuardError, Limits, SqlGuard, ValidatedQuery

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "hmda.duckdb"
CSV_PATH = ROOT / "data" / "raw" / "county_06037-06083.csv"

pytestmark = pytest.mark.skipif(not DB_PATH.exists(), reason="run scripts/build_db.py first")


@pytest.fixture(scope="module")
def guard():
    return SqlGuard(DB_PATH)


def rejected(guard, sql):
    with pytest.raises(GuardError) as info:
        guard.validate(sql)
    return info.value


# --- Allowed queries -----------------------------------------------------------------------

@pytest.fixture(scope="module")
def reference():
    with contextlib.redirect_stdout(io.StringIO()):
        return {
            "amounts": reference_checks.check_loan_amounts()["originated"],
            "denials": reference_checks.check_denial_reasons()["denied"],
        }


def test_average_loan_amount_baseline_matches_reference(guard, reference):
    result = guard.validate_and_run(baseline.AVERAGE_LOAN_AMOUNT_SQL)
    assert not result.truncated
    actual = {str(code): (count, mean, median) for code, _, count, mean, median in result.rows}
    for code, stats in reference["amounts"].items():
        count, mean, median = actual[code]
        assert count == stats["count"]
        assert math.isclose(mean, stats["mean"], rel_tol=0, abs_tol=baseline.MEAN_TOLERANCE_DOLLARS)
        assert median == stats["median"]


def test_denial_reasons_baseline_matches_reference(guard, reference):
    result = guard.validate_and_run(baseline.DENIAL_REASONS_SQL)
    expected = [(code, count) for code, count in reference["denials"]["reasons"].items() if count]
    assert [(str(code), count) for code, _, count in result.rows] == expected


@pytest.mark.parametrize("sql", [
    "WITH o AS (SELECT loan_type, loan_amount FROM applications WHERE action_taken = 1) "
    "SELECT loan_type, median(loan_amount) FROM o GROUP BY loan_type",
    "SELECT l.label, count(*) FROM applications a JOIN action_taken_labels l ON l.code = a.action_taken GROUP BY l.label",
    "SELECT count(*) FROM applications;",
    "-- leading comment\nSELECT count(*) /* inline */ FROM applications",
    "SELECT 1 /* ; DROP TABLE applications */",
    'SELECT "LOAN_AMOUNT" FROM "APPLICATIONS" LIMIT 1',
    "SELECT loan_type FROM applications UNION SELECT code FROM loan_type_labels",
    "SELECT row_id, rank() OVER (ORDER BY loan_amount DESC) AS r FROM applications LIMIT 5",
    "SELECT CASE WHEN loan_amount > 1000000 THEN 'large' ELSE 'other' END AS size, count(*) FROM applications GROUP BY size",
    "SELECT CAST(loan_amount AS DOUBLE) / 1000 FROM applications LIMIT 1",
    "SELECT d.reason_code FROM applications JOIN denial_reasons d USING (row_id) WHERE action_taken = 3 LIMIT 1",
])
def test_accepts_common_query_shapes(guard, sql):
    assert isinstance(guard.validate(sql), ValidatedQuery)
    guard.validate_and_run(sql)


# --- Rejected by the validator -------------------------------------------------------------

@pytest.mark.parametrize("sql", [
    "SELECT 1; SELECT 2",
    "SELECT 1; DROP TABLE applications",
    "SELECT 1 -- comment\n; DROP TABLE applications",
])
def test_rejects_multiple_statements(guard, sql):
    assert rejected(guard, sql).category == "multiple_statements"


@pytest.mark.parametrize("sql", [
    "INSERT INTO loan_type_labels VALUES (9, 'x')",
    "UPDATE applications SET loan_amount = 0",
    "DELETE FROM applications",
    "CREATE TABLE x AS SELECT 1",
    "DROP TABLE applications",
    "ALTER TABLE applications ADD COLUMN x INT",
    "COPY applications TO 'out.csv'",
    "ATTACH 'other.db'",
    "DETACH other",
    "INSTALL httpfs",
    "LOAD httpfs",
    "SET threads = 1",
    "RESET threads",
    "PRAGMA database_list",
    "CALL pragma_version()",
    "EXPORT DATABASE 'out'",
    "IMPORT DATABASE 'out'",
    "CHECKPOINT",
    "USE hmda",
    "DESCRIBE applications",
    "SUMMARIZE applications",
    "SHOW TABLES",
    "EXPLAIN SELECT 1",
    "VALUES (1)",
])
def test_rejects_non_select_statements(guard, sql):
    # Which parser catches it first decides the category; either way it never runs.
    assert rejected(guard, sql).category in {"not_select", "parse_error"}


@pytest.mark.parametrize("sql, category", [
    ("SELECT * FROM raw_lar", "table_not_allowed"),
    ('SELECT * FROM "RAW_LAR"', "table_not_allowed"),
    ("SELECT * FROM main.raw_lar", "qualified_name"),
    ("SELECT * FROM hmda.main.raw_lar", "qualified_name"),
    ("SELECT * FROM main.applications", "qualified_name"),
    ("SELECT * FROM information_schema.tables", "qualified_name"),
    ("SELECT * FROM sqlite_master", "table_not_allowed"),
    ("SELECT * FROM loans", "table_not_allowed"),
    ("SELECT * FROM applications WHERE row_id IN (SELECT row_id FROM raw_lar)", "table_not_allowed"),
    ("WITH r AS (SELECT * FROM raw_lar) SELECT * FROM r", "table_not_allowed"),
    ("SELECT * FROM 'data/raw/county_06037-06083.csv'", "table_not_allowed"),
])
def test_rejects_unapproved_tables(guard, sql, category):
    assert rejected(guard, sql).category == category


@pytest.mark.parametrize("sql", [
    # WITH nested inside a CTE's definition
    "WITH b AS (WITH c AS (SELECT loan_type FROM applications) SELECT * FROM c) SELECT * FROM b",
    # a later CTE may use an earlier one
    "WITH a AS (SELECT loan_type FROM applications), b AS (SELECT * FROM a) SELECT * FROM b",
    # WITH inside a FROM subquery, used within that subquery
    "SELECT * FROM (WITH x AS (SELECT code FROM loan_type_labels) SELECT * FROM x) AS s",
    # an outer CTE is visible inside subqueries
    "WITH x AS (SELECT code FROM loan_type_labels) SELECT * FROM (SELECT * FROM x) AS s",
    "WITH x AS (SELECT code FROM loan_type_labels) "
    "SELECT count(*) FROM applications WHERE loan_type IN (SELECT code FROM x)",
    # a CTE on a set operation is visible in both branches
    "WITH x AS (SELECT code FROM loan_type_labels) SELECT code FROM x UNION SELECT code FROM x",
    # a recursive CTE may refer to itself
    "WITH RECURSIVE t(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM t WHERE n < 5) SELECT * FROM t",
])
def test_accepts_ctes_used_within_scope(guard, sql):
    guard.validate_and_run(sql)


@pytest.mark.parametrize("sql", [
    # a CTE defined in a FROM subquery is not visible in the outer query
    "SELECT * FROM (WITH raw_lar AS (SELECT 1 AS a) SELECT * FROM raw_lar) AS s, raw_lar",
    # ... nor in a sibling subquery
    "SELECT * FROM (WITH raw_lar AS (SELECT 1 AS a) SELECT * FROM raw_lar) AS s1, (SELECT * FROM raw_lar) AS s2",
    # ... nor when it is defined in a WHERE subquery
    "SELECT * FROM raw_lar WHERE 1 IN (WITH raw_lar AS (SELECT 1 AS a) SELECT a FROM raw_lar)",
    # a CTE nested inside another CTE's definition is not visible to the outer query
    "WITH b AS (WITH raw_lar AS (SELECT 1 AS a) SELECT * FROM raw_lar) SELECT * FROM b, raw_lar",
    # an earlier CTE cannot use a later one
    "WITH a AS (SELECT * FROM raw_lar), raw_lar AS (SELECT 1 AS x) SELECT * FROM a",
    # a non-recursive CTE cannot refer to itself
    "WITH raw_lar AS (SELECT * FROM raw_lar) SELECT * FROM raw_lar",
])
def test_rejects_cte_names_used_outside_their_scope(guard, sql):
    assert rejected(guard, sql).category == "table_not_allowed"


@pytest.mark.parametrize("sql", [
    "SELECT * FROM read_csv('data/raw/county_06037-06083.csv')",
    "SELECT * FROM read_parquet('x.parquet')",
    "SELECT * FROM read_text('/etc/passwd')",
    "SELECT * FROM glob('*')",
    "SELECT * FROM query('SELECT * FROM raw_lar')",
    "SELECT * FROM query_table('raw_lar')",
    "SELECT * FROM range(10)",
    "SELECT * FROM duckdb_tables()",
    "SELECT * FROM duckdb_settings()",
    "SELECT * FROM applications a, LATERAL (SELECT 1)",
])
def test_rejects_table_functions(guard, sql):
    assert rejected(guard, sql).category == "table_function"


@pytest.mark.parametrize("sql", [
    "SELECT current_setting('threads')",
    "SELECT version()",
    "SELECT md5('x')",              # harmless, but not allowlisted: the allowlist fails closed
    "SELECT read_blob('x')",
    "SELECT unnest([1, 2])",
    "SELECT getenv('HOME')",
    "SELECT 1 WHERE EXISTS (SELECT 1 FROM applications)",  # EXISTS is not allowlisted
])
def test_rejects_functions_not_on_allowlist(guard, sql):
    assert rejected(guard, sql).category == "function_not_allowed"


# --- Boolean operators (regression: sqlglot models AND/OR as functions) -----------------------

def test_and_filter_matches_reference(guard, reference):
    result = guard.validate_and_run(
        "SELECT count(*) FROM applications WHERE action_taken = 1 AND loan_type = 1")
    assert result.rows == [(reference["amounts"]["1"]["count"],)]


def test_or_filter_matches_reference(guard, reference):
    result = guard.validate_and_run(
        "SELECT count(*) FROM applications WHERE action_taken = 1 AND (loan_type = 2 OR loan_type = 3)")
    expected = reference["amounts"]["2"]["count"] + reference["amounts"]["3"]["count"]
    assert result.rows == [(expected,)]


@pytest.mark.parametrize("sql", [
    "SELECT count(*) FROM applications WHERE loan_type = 1 OR loan_type = 2",
    "SELECT count(*) FROM applications WHERE NOT (loan_type = 1 AND county_code = '06037')",
    "SELECT loan_type, count(*) FROM applications GROUP BY loan_type HAVING count(*) > 10 AND min(loan_amount) > 0",
    "SELECT count(*) FROM applications a JOIN loan_type_labels l ON l.code = a.loan_type AND l.code < 3",
    "SELECT sum(CASE WHEN loan_type = 1 AND county_code = '06083' THEN 1 ELSE 0 END) FROM applications",
    "SELECT count(*) FROM applications WHERE loan_amount BETWEEN 100000 AND 200000",
])
def test_accepts_boolean_operators(guard, sql):
    guard.validate_and_run(sql)


@pytest.mark.parametrize("sql, category", [
    ("SELECT count(*) FROM applications WHERE action_taken = 1 AND md5('x') = 'y'", "function_not_allowed"),
    ("SELECT count(*) FROM applications WHERE loan_type = 1 OR current_setting('threads') = '4'",
     "function_not_allowed"),
    ("SELECT count(*) FROM applications WHERE action_taken = 1 AND loan_type IN (SELECT * FROM read_csv('x.csv'))",
     "table_function"),
    ("SELECT count(*) FROM applications WHERE action_taken = 1 AND credit_score > 700", "unknown_column"),
])
def test_boolean_operators_do_not_bypass_other_checks(guard, sql, category):
    assert rejected(guard, sql).category == category


def test_unknown_column_gives_helpful_message(guard):
    error = rejected(guard, "SELECT loan_amt FROM applications")
    assert error.category == "unknown_column"
    assert "loan_amt" in error.message


def test_unknown_column_in_subquery(guard):
    assert rejected(guard, "SELECT * FROM (SELECT nope FROM applications)").category == "unknown_column"


@pytest.mark.parametrize("sql, category", [
    ("", "empty"),
    ("   \n ", "empty"),
    ("-- only a comment", "empty"),
    ("SELEC 1", "parse_error"),
    ("SELECT FROM WHERE", "parse_error"),
])
def test_rejects_malformed_input(guard, sql, category):
    assert rejected(guard, sql).category == category


def test_run_only_accepts_validated_queries(guard):
    with pytest.raises(TypeError):
        guard.run("SELECT 1")


# --- Second layer: the connection itself, with the validator bypassed -----------------------

@pytest.mark.parametrize("sql", [
    f"SELECT * FROM read_csv('{CSV_PATH}')",
    f"SELECT * FROM '{CSV_PATH}'",
    "COPY applications TO 'guard_test_out.csv'",
    "ATTACH 'guard_test_other.db' AS other",
    "INSTALL httpfs",
    "LOAD httpfs",
    "SET memory_limit = '10GB'",
    "SET enable_external_access = true",
    "SET lock_configuration = false",
    "SET max_temp_directory_size = '100GB'",
    "CREATE TABLE x AS SELECT 1",
    "INSERT INTO loan_type_labels VALUES (9, 'x')",
    "SELECT * FROM raw_lar",
    "SELECT * FROM glob('*')",
])
def test_connection_blocks_hostile_sql_without_validator(guard, sql):
    with closing(guard.connect()) as con:
        with pytest.raises(duckdb.Error):
            con.execute(sql).fetchall()
    assert not (Path.cwd() / "guard_test_out.csv").exists()
    assert not (Path.cwd() / "guard_test_other.db").exists()


def test_connection_settings_are_applied(guard):
    with closing(guard.connect()) as con:
        settings = dict(con.execute(
            "SELECT name, value FROM duckdb_settings() WHERE name IN "
            "('enable_external_access', 'autoload_known_extensions', 'autoinstall_known_extensions', "
            "'allow_community_extensions', 'lock_configuration', 'threads', 'access_mode')"
        ).fetchall())
        memory_limit = con.execute("SELECT current_setting('memory_limit')").fetchone()[0]
        temp_limit = con.execute("SELECT current_setting('max_temp_directory_size')").fetchone()[0]
    assert settings["enable_external_access"] == "false"
    assert settings["autoload_known_extensions"] == "false"
    assert settings["autoinstall_known_extensions"] == "false"
    assert settings["allow_community_extensions"] == "false"
    assert settings["lock_configuration"] == "true"
    assert settings["threads"] == "4"
    assert settings["access_mode"] == "read_only"
    assert memory_limit.endswith("MiB") or memory_limit.endswith("GiB")
    assert float(memory_limit.split()[0]) <= 1024
    assert temp_limit == "953.6 MiB"  # DuckDB reports the default "1GB" (10**9 bytes) in MiB


def test_guard_refuses_database_with_extra_tables(tmp_path):
    db = tmp_path / "extra.duckdb"
    with closing(duckdb.connect(str(db))) as con:
        con.execute(build_db.SCHEMA)
        con.execute("CREATE TABLE raw_lar (x VARCHAR)")
    with pytest.raises(GuardError) as info:
        SqlGuard(db)
    assert info.value.category == "database_mismatch"


# --- Limits --------------------------------------------------------------------------------

RUNAWAY_SQL = "SELECT count(*) FROM applications a, applications b, applications c"


def run_in_background(guard, sql):
    """Run a query in a daemon thread, so a broken timeout fails the test instead of hanging it."""
    outcome = {}

    def target():
        try:
            guard.validate_and_run(sql)
            outcome["result"] = "finished"
        except GuardError as error:
            outcome["result"] = error.category

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, outcome


def test_runaway_query_is_stopped_and_next_query_works():
    timeout = 0.5
    guard = SqlGuard(DB_PATH, Limits(timeout_seconds=timeout))
    thread, outcome = run_in_background(guard, RUNAWAY_SQL)
    thread.join(timeout + 2.0)
    assert not thread.is_alive(), "runaway query was not stopped by the timeout"
    assert outcome["result"] == "timeout"
    assert guard.validate_and_run("SELECT count(*) FROM applications").rows == [(208_881,)]


@pytest.mark.parametrize("returned, truncated", [(999, False), (1000, False), (1001, True), (208_881, True)])
def test_row_limit_truncates_with_flag(returned, truncated):
    guard = SqlGuard(DB_PATH, Limits(max_rows=1000))
    result = guard.validate_and_run(f"SELECT row_id FROM applications WHERE row_id <= {returned} ORDER BY row_id")
    assert result.truncated is truncated
    assert result.row_limit == 1000
    assert len(result.rows) == min(returned, 1000)
    # Truncation keeps the query's own ordering (no rewrite of the SQL).
    assert result.rows[0] == (1,)
    assert result.rows[-1] == (min(returned, 1000),)


def test_limits_are_configurable():
    result = SqlGuard(DB_PATH, Limits(max_rows=5)).validate_and_run("SELECT row_id FROM applications")
    assert len(result.rows) == 5 and result.truncated and result.row_limit == 5


def test_timeout_in_one_request_does_not_affect_another():
    timeout = 1.5
    guard = SqlGuard(DB_PATH, Limits(timeout_seconds=timeout))
    thread, outcome = run_in_background(guard, RUNAWAY_SQL)
    time.sleep(0.2)
    quick = guard.validate_and_run("SELECT count(*) FROM denial_reasons")
    thread.join(timeout + 2.0)
    assert quick.rows == [(48_865,)]
    assert not thread.is_alive(), "runaway query was not stopped by the timeout"
    assert outcome["result"] == "timeout"


@pytest.mark.parametrize("sql", [
    "SELECT CAST(county_code AS INTEGER) * 0 + CAST('abc' AS INTEGER) FROM applications",
    "SELECT county_code::DATE FROM applications",
])
def test_execution_errors_do_not_leak_paths(guard, sql):
    with pytest.raises(GuardError) as info:
        guard.validate_and_run(sql)
    assert info.value.category == "execution_error"
    assert str(ROOT) not in info.value.message
    assert "/Users" not in info.value.message
