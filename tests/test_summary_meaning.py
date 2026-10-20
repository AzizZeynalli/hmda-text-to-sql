"""Tests for backend/summary_meaning.py: metric columns must be supported direct aggregates.

Checks run on the qualified tree from SqlGuard.validate, and through the pipeline with a fake
model (no API calls). Need data/hmda.duckdb (scripts/build_db.py).
"""
from pathlib import Path

import pytest

from model_client import FakeModel
from pipeline import answer_question
from prompt import build_prompt_context
from sql_guard import SqlGuard
from summary_meaning import check_metric_columns

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "hmda.duckdb"

pytestmark = pytest.mark.skipif(not DB_PATH.exists(), reason="run scripts/build_db.py first")

AMOUNTS = {"mean_loan_amount", "median_loan_amount", "record_count"}


@pytest.fixture(scope="module")
def guard():
    return SqlGuard(DB_PATH)


@pytest.fixture(scope="module")
def context(guard):
    return build_prompt_context(guard.schema)


def check(guard, sql, names):
    check_metric_columns(guard.validate(sql).tree, names)


# --- Accepted: the supported aggregates, under any table alias ----------------------------------

@pytest.mark.parametrize("sql, names", [
    ("SELECT COUNT(*) AS record_count FROM applications", {"record_count"}),
    ("SELECT COUNT(a.row_id) AS record_count FROM applications a", {"record_count"}),
    ("SELECT COUNT(DISTINCT a.row_id) AS application_count FROM applications AS a "
     "WHERE a.action_taken IN (1, 2, 3, 4, 5)", {"application_count"}),
    # unqualified columns are resolved to applications
    ("SELECT AVG(loan_amount) AS mean_loan_amount, MEDIAN(loan_amount) AS median_loan_amount, "
     "COUNT(*) AS record_count FROM applications WHERE action_taken = 1", AMOUNTS),
    # plain label join, either side of the ON clause, INNER or LEFT [OUTER]
    ("SELECT l.label AS loan_type, AVG(a.loan_amount) AS mean_loan_amount, MEDIAN(a.loan_amount) AS "
     "median_loan_amount, COUNT(*) AS record_count FROM applications a LEFT OUTER JOIN loan_type_labels l "
     "ON a.loan_type = l.code WHERE a.action_taken = 1 GROUP BY l.label", AMOUNTS),
    ("SELECT t.label AS outcome, COUNT(*) AS record_count FROM applications a "
     "INNER JOIN action_taken_labels t ON t.code = a.action_taken GROUP BY t.label", {"record_count"}),
    ("SELECT l.label AS loan_type, t.label AS outcome, COUNT(DISTINCT a.row_id) AS record_count "
     "FROM applications a JOIN loan_type_labels l ON l.code = a.loan_type "
     "LEFT JOIN action_taken_labels t ON t.code = a.action_taken GROUP BY l.label, t.label", {"record_count"}),
    # aliases that sound like the other table still resolve to the table they name
    ("SELECT a.label AS loan_type, COUNT(l.row_id) AS record_count, AVG(l.loan_amount) AS mean_loan_amount, "
     "MEDIAN(l.loan_amount) AS median_loan_amount FROM applications AS l JOIN loan_type_labels AS a "
     "ON a.code = l.loan_type WHERE l.action_taken = 1 GROUP BY a.label", AMOUNTS),
])
def test_supported_aggregates_are_accepted(guard, sql, names):
    check(guard, sql, names)


def test_only_the_named_metric_columns_are_checked(guard):
    # The other numbers are left to the summary functions, which reject unexplained numbers.
    check(guard, "SELECT county_code, COUNT(*) AS record_count, SUM(loan_amount) AS total_amount "
                 "FROM applications GROUP BY county_code", {"record_count"})
    check(guard, "SELECT SUM(loan_amount) AS total_amount FROM applications", set())


# --- Misleading aliases and unsupported expressions: a familiar name is not enough -------------

@pytest.mark.parametrize("projection, name", [
    # a different aggregate or column under a metric's name
    ("SUM(loan_amount) AS record_count", "record_count"),
    ("AVG(action_taken) AS mean_loan_amount", "mean_loan_amount"),
    ("MEDIAN(loan_amount) AS mean_loan_amount", "mean_loan_amount"),
    ("AVG(loan_amount) AS median_loan_amount", "median_loan_amount"),
    ("MAX(loan_amount) AS median_loan_amount", "median_loan_amount"),
    ("COUNT(*) AS mean_loan_amount", "mean_loan_amount"),
    ("COUNT(loan_amount) AS record_count", "record_count"),
    ("COUNT(DISTINCT loan_type) AS application_count", "application_count"),
    ("COUNT(1) AS record_count", "record_count"),
    ("QUANTILE_CONT(loan_amount, 0.5) AS median_loan_amount", "median_loan_amount"),
    # the right aggregate, but computed on or wrapped
    ("ROUND(AVG(loan_amount), 2) AS mean_loan_amount", "mean_loan_amount"),
    ("CAST(COUNT(*) AS INTEGER) AS record_count", "record_count"),
    ("COUNT(*) * 1 AS record_count", "record_count"),
    ("(COUNT(*)) AS record_count", "record_count"),
    ("COUNT(*) FILTER (WHERE loan_type = 1) AS record_count", "record_count"),
    ("COUNT(*) OVER () AS record_count", "record_count"),
    ("AVG(DISTINCT loan_amount) AS mean_loan_amount", "mean_loan_amount"),
    ("MEDIAN(DISTINCT loan_amount) AS median_loan_amount", "median_loan_amount"),
])
def test_misleading_or_computed_metric_is_rejected(guard, projection, name):
    with pytest.raises(ValueError, match=f"^{name} must be "):
        check(guard, f"SELECT {projection} FROM applications", {name})


def test_table_alias_named_applications_is_not_the_records_table(guard):
    sql = ("SELECT COUNT(DISTINCT applications.code) AS record_count FROM applications AS a "
           "JOIN loan_type_labels AS applications ON applications.code = a.loan_type")
    with pytest.raises(ValueError, match="^record_count must be "):
        check(guard, sql, {"record_count"})


def test_repeated_metric_name_is_rejected(guard):
    sql = "SELECT COUNT(*) AS record_count, SUM(loan_amount) AS record_count FROM applications"
    with pytest.raises(ValueError, match="more than one record_count column"):
        check(guard, sql, {"record_count"})


def test_metric_missing_from_the_select_list_is_rejected(guard):
    with pytest.raises(ValueError, match="record_count could not be traced"):
        check(guard, "SELECT COUNT(*) AS n FROM applications", {"record_count"})


# --- Unsupported query shapes, even when the numbers would be right ---------------------------

@pytest.mark.parametrize("sql, message", [
    ("SELECT COUNT(*) AS record_count FROM applications WHERE action_taken = 1 "
     "UNION ALL SELECT COUNT(*) FROM applications WHERE action_taken = 3", "not a set operation"),
    ("WITH t AS (SELECT * FROM applications) SELECT COUNT(*) AS record_count FROM t",
     "without CTEs or subqueries"),
    ("SELECT COUNT(*) AS record_count FROM (SELECT * FROM applications) s", "without CTEs or subqueries"),
    ("SELECT (SELECT COUNT(*) FROM applications) AS record_count", "without CTEs or subqueries"),
    ("SELECT COUNT(*) AS record_count FROM applications "
     "WHERE loan_amount > (SELECT AVG(loan_amount) FROM applications)", "without CTEs or subqueries"),
    # applications must be the FROM table; a label table LEFT JOIN applications counts unmatched labels
    ("SELECT l.label AS loan_type, COUNT(*) AS record_count FROM loan_type_labels l "
     "LEFT JOIN applications a ON a.loan_type = l.code GROUP BY l.label", "reads applications in FROM"),
    # joins other than plain label joins
    ("SELECT COUNT(*) AS record_count FROM applications a JOIN applications b ON b.row_id = a.row_id",
     "plain label joins"),
    ("SELECT COUNT(*) AS record_count FROM applications a JOIN denial_reasons d ON d.row_id = a.row_id",
     "plain label joins"),
    ("SELECT COUNT(*) AS record_count FROM applications a JOIN loan_type_labels l ON l.code = a.action_taken",
     "plain label joins"),
    ("SELECT COUNT(*) AS record_count FROM applications a JOIN loan_type_labels l "
     "ON l.code = a.loan_type AND l.label <> 'VA'", "plain label joins"),
    ("SELECT COUNT(*) AS record_count FROM applications a RIGHT JOIN loan_type_labels l ON l.code = a.loan_type",
     "plain label joins"),
    ("SELECT COUNT(*) AS record_count FROM applications a CROSS JOIN loan_type_labels l", "plain label joins"),
    ("SELECT COUNT(*) AS record_count FROM applications a, loan_type_labels l WHERE l.code = a.loan_type",
     "plain label joins"),
])
def test_unsupported_shapes_are_rejected(guard, sql, message):
    with pytest.raises(ValueError, match=message):
        check(guard, sql, {"record_count"})


# --- Through the pipeline: rows are kept, only the summary falls back --------------------------

def ask(guard, context, sql, scope="codes", codes=(1,)):
    reply = {"reply": {"kind": "sql", "sql": sql,
                       "population": {"scope": scope, "action_taken": list(codes)},
                       "assumptions": [], "explanation": "Computes the requested figures."}}
    model = FakeModel({"q": reply})
    return answer_question("q", guard=guard, model=model, context=context)


@pytest.mark.parametrize("sql, scope, codes, note", [
    ("SELECT county_code, SUM(loan_amount) AS record_count FROM applications WHERE action_taken = 1 "
     "GROUP BY county_code ORDER BY county_code", "codes", (1,), "No summary: record_count must be "),
    # the s03 shape from the Sonnet supplementary run: the mean rounded to cents
    ("SELECT ROUND(AVG(a.loan_amount), 2) AS mean_loan_amount, MEDIAN(a.loan_amount) AS median_loan_amount, "
     "COUNT(*) AS record_count FROM applications a WHERE a.action_taken = 1 AND a.loan_type = 1 "
     "AND a.county_code = '06083'", "codes", (1,), "No summary: mean_loan_amount must be "),
    ("WITH t AS (SELECT * FROM applications) SELECT COUNT(*) AS record_count FROM t", "all", (),
     "No summary: The summary needs a single SELECT without CTEs or subqueries."),
])
def test_unsupported_metric_keeps_the_rows(guard, context, sql, scope, codes, note):
    result = ask(guard, context, sql, scope, codes)
    assert result.status == "answered"
    assert result.result.rows and result.result.rows == guard.validate_and_run(sql).rows
    assert result.answer_text is None and result.answer_note.startswith(note)


def test_supported_metric_under_misleading_table_aliases_is_summarized(guard, context):
    sql = ("SELECT a.label AS loan_type, COUNT(l.row_id) AS record_count FROM applications AS l "
           "JOIN loan_type_labels AS a ON a.code = l.loan_type WHERE l.action_taken = 1 "
           "GROUP BY a.label, a.code ORDER BY a.code")
    result = ask(guard, context, sql)
    assert result.answer_note is None
    assert result.answer_text.splitlines()[1] == "By loan_type:"
