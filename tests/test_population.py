"""Tests for backend/population.py. Need data/hmda.duckdb (scripts/build_db.py) for qualification."""
from pathlib import Path

import pytest

from population import ALL, NONE, Population, PopulationError, check_declared, derive_population
from sql_guard import SqlGuard

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "hmda.duckdb"

pytestmark = pytest.mark.skipif(not DB_PATH.exists(), reason="run scripts/build_db.py first")


@pytest.fixture(scope="module")
def guard():
    return SqlGuard(DB_PATH)


def population(guard, sql):
    return derive_population(guard.validate(sql).tree)


def codes(*values):
    return Population("codes", tuple(values))


@pytest.mark.parametrize("sql, expected", [
    # plain filters
    ("SELECT count(*) FROM applications WHERE action_taken = 1", codes(1)),
    ("SELECT count(*) FROM applications WHERE 1 = action_taken", codes(1)),
    ("SELECT count(*) FROM applications WHERE action_taken IN (3, 7, 3)", codes(3, 7)),
    ("SELECT count(*) FROM applications WHERE action_taken = 1 AND loan_type = 1", codes(1)),
    ("SELECT count(*) FROM applications WHERE loan_type = 1 AND (county_code = '06037' AND action_taken = 1)",
     codes(1)),
    ("SELECT count(*) FROM applications WHERE action_taken = 1 AND (loan_type = 2 OR loan_type = 3)", codes(1)),
    # no filter
    ("SELECT count(*) FROM applications", ALL),
    ("SELECT count(*) FROM applications WHERE loan_type = 1", ALL),
    # outcome grouping and label joins
    ("SELECT a.action_taken, l.label, count(*) FROM applications a "
     "JOIN action_taken_labels l ON l.code = a.action_taken GROUP BY a.action_taken, l.label "
     "ORDER BY a.action_taken", ALL),
    ("SELECT l.label, count(*) FROM applications a JOIN action_taken_labels l ON a.action_taken = l.code "
     "WHERE a.action_taken IN (3, 7) GROUP BY l.label", codes(3, 7)),
    ("SELECT action_taken AS outcome, count(*) FROM applications GROUP BY outcome ORDER BY outcome", ALL),
    # CTEs: filter inside, outcome passed through for grouping and a label join
    ("WITH o AS (SELECT loan_type, loan_amount FROM applications WHERE action_taken = 1) "
     "SELECT loan_type, median(loan_amount) FROM o GROUP BY loan_type", codes(1)),
    ("WITH o AS (SELECT action_taken AS outcome FROM applications) "
     "SELECT l.label, count(*) FROM o JOIN action_taken_labels l ON l.code = o.outcome GROUP BY l.label", ALL),
    # denial reasons joined on row_id, and the combined denial result
    ("SELECT d.reason_code, count(DISTINCT d.row_id) FROM denial_reasons d "
     "JOIN applications a ON a.row_id = d.row_id WHERE a.action_taken = 3 GROUP BY d.reason_code", codes(3)),
    ("SELECT d.reason_code FROM applications a JOIN denial_reasons d USING (row_id) WHERE a.action_taken = 7",
     codes(7)),
    ("SELECT 'reason' AS row_type, count(*) AS n FROM denial_reasons d JOIN applications a ON a.row_id = d.row_id "
     "WHERE a.action_taken = 3 UNION ALL "
     "SELECT 'total', count(*) FROM applications a WHERE a.action_taken = 3 ORDER BY row_type", codes(3)),
    # label tables only
    ("SELECT code, label FROM loan_type_labels", NONE),
])
def test_derives_supported_populations(guard, sql, expected):
    assert population(guard, sql) == expected


@pytest.mark.parametrize("sql", [
    # filters in positions the check does not read
    "SELECT count(*) FROM applications WHERE action_taken = 1 OR loan_type = 2",
    "SELECT count(*) FROM applications WHERE NOT action_taken = 1",
    "SELECT count(*) FROM applications WHERE action_taken <> 1",
    "SELECT count(*) FROM applications WHERE action_taken NOT IN (6)",
    "SELECT count(*) FROM applications WHERE action_taken BETWEEN 1 AND 5",
    "SELECT count(*) FROM applications WHERE action_taken > 2",
    "SELECT sum(CASE WHEN action_taken = 3 THEN 1 ELSE 0 END), count(*) FROM applications",
    "SELECT count(*) FILTER (WHERE action_taken = 3) FROM applications",
    "SELECT action_taken, count(*) FROM applications GROUP BY action_taken HAVING action_taken = 1",
    "SELECT action_taken = 1 AS originated FROM applications",
    "SELECT count(DISTINCT action_taken) FROM applications",
    "SELECT count(*) FROM applications a JOIN action_taken_labels l ON l.code = a.action_taken AND a.action_taken = 3",
    "SELECT count(*) FROM applications a JOIN action_taken_labels l ON l.code = a.action_taken WHERE l.code = 3",
    "SELECT count(*) FROM applications a JOIN action_taken_labels l ON l.code = a.action_taken "
    "WHERE l.label = 'Loan originated'",
    "SELECT count(*) FROM applications a JOIN action_taken_labels l ON l.code = a.action_taken "
    "AND l.label = 'Loan originated'",
    "SELECT count(*) FROM applications a JOIN action_taken_labels l ON l.code = a.action_taken "
    "GROUP BY l.label HAVING l.label = 'Loan originated'",
    "SELECT count(*) FROM applications a JOIN loan_type_labels l ON l.code = a.action_taken",
    # filters over passed-through columns
    "WITH o AS (SELECT action_taken, loan_amount FROM applications) SELECT avg(loan_amount) FROM o "
    "WHERE o.action_taken = 1",
    "WITH o AS (SELECT action_taken AS outcome, loan_amount FROM applications) SELECT avg(loan_amount) FROM o "
    "WHERE outcome = 1",
    "SELECT avg(loan_amount) FROM (SELECT * FROM applications) s WHERE s.action_taken = 1",
    # subqueries
    "SELECT count(*) FROM applications WHERE row_id IN (SELECT row_id FROM applications WHERE action_taken = 3)",
    "SELECT count(*) FROM applications a WHERE a.loan_amount > "
    "(SELECT avg(b.loan_amount) FROM applications b WHERE b.action_taken = a.action_taken)",
    # different populations across references
    "SELECT count(*) FROM applications WHERE action_taken = 1 UNION ALL "
    "SELECT count(*) FROM applications WHERE action_taken = 3",
    "SELECT 'reason', count(*) FROM denial_reasons d JOIN applications a ON a.row_id = d.row_id "
    "WHERE a.action_taken = 3 UNION ALL SELECT 'total', count(*) FROM applications",
    # malformed filters
    "SELECT count(*) FROM applications WHERE action_taken = 1 AND action_taken IN (1, 3)",
    "SELECT count(*) FROM applications WHERE action_taken = 9",
    "SELECT count(*) FROM applications WHERE action_taken = '1'",
    "SELECT count(*) FROM applications WHERE action_taken = loan_type",
    # denial_reasons without a row_id join to applications in the same SELECT
    "SELECT reason_code, count(*) FROM denial_reasons GROUP BY reason_code",
    "SELECT reason_code, count(*) FROM denial_reasons WHERE row_id IN "
    "(SELECT row_id FROM applications WHERE action_taken = 3) GROUP BY reason_code",
    "SELECT d.reason_code FROM denial_reasons d JOIN applications a ON a.row_id = d.slot WHERE a.action_taken = 3",
    "WITH r AS (SELECT row_id, reason_code FROM denial_reasons) "
    "SELECT r.reason_code FROM r JOIN applications a ON a.row_id = r.row_id WHERE a.action_taken = 3",
])
def test_rejects_unverifiable_populations(guard, sql):
    with pytest.raises(PopulationError) as info:
        population(guard, sql)
    assert info.value.category == "population_unverified"


def test_declared_population_must_match():
    check_declared(codes(3), codes(3))
    with pytest.raises(PopulationError) as info:
        check_declared(ALL, codes(1))
    assert info.value.category == "population_mismatch"
    assert "declares all" in info.value.message and "action_taken [1]" in info.value.message
