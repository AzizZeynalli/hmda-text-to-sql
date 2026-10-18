"""Run the baseline SQL for the two starter questions and compare it with reference_checks.py.

Usage: .venv/bin/python eval/compare_sql_to_reference.py

The SQL runs against data/hmda.duckdb (built by scripts/build_db.py) on a read-only connection.
The expected values come from reference_checks.py, which reads the raw CSV independently.
Defaults (see docs/decisions.md): average loan amount uses originated loans only
(action_taken = 1); denial reasons use denied applications only (action_taken = 3).
"""
import contextlib
import io
import math
from pathlib import Path

import duckdb

import reference_checks

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "hmda.duckdb"

# Means are DOUBLE in DuckDB and exact rationals in statistics.mean; allow a sub-cent difference.
MEAN_TOLERANCE_DOLLARS = 0.005

AVERAGE_LOAN_AMOUNT_SQL = """
SELECT a.loan_type,
       l.label AS loan_type_label,
       count(*) AS loans,
       avg(a.loan_amount) AS mean_loan_amount,
       median(a.loan_amount) AS median_loan_amount
FROM applications AS a
JOIN loan_type_labels AS l ON l.code = a.loan_type
WHERE a.action_taken = 1
GROUP BY a.loan_type, l.label
ORDER BY a.loan_type
"""

DENIAL_REASONS_SQL = """
SELECT d.reason_code,
       l.label AS denial_reason,
       count(DISTINCT d.row_id) AS applications
FROM denial_reasons AS d
JOIN applications AS a ON a.row_id = d.row_id
JOIN denial_reason_labels AS l ON l.code = d.reason_code
WHERE a.action_taken = 3
GROUP BY d.reason_code, l.label
ORDER BY applications DESC, d.reason_code
"""

# Context for the denial answer: how many denied applications report no reason, and why.
DENIAL_STATUS_SQL = """
SELECT a.denial_reason_status,
       count(*) AS applications
FROM applications AS a
WHERE a.action_taken = 3
GROUP BY a.denial_reason_status
ORDER BY a.denial_reason_status
"""


def compare_loan_amounts(con, expected):
    problems = []
    rows = con.execute(AVERAGE_LOAN_AMOUNT_SQL).fetchall()
    actual = {str(code): (count, mean, median) for code, _, count, mean, median in rows}

    for code, stats in expected.items():
        if stats["count"] == 0:
            if code in actual:
                problems.append(f"loan_type {code}: SQL returned a row, reference has none")
            continue
        if code not in actual:
            problems.append(f"loan_type {code}: missing from SQL result")
            continue
        count, mean, median = actual[code]
        if count != stats["count"]:
            problems.append(f"loan_type {code}: count {count:,} != {stats['count']:,}")
        if not math.isclose(mean, stats["mean"], rel_tol=0, abs_tol=MEAN_TOLERANCE_DOLLARS):
            problems.append(f"loan_type {code}: mean {mean!r} != {stats['mean']!r}")
        if median != stats["median"]:
            problems.append(f"loan_type {code}: median {median!r} != {stats['median']!r}")
    for code in actual.keys() - expected.keys():
        problems.append(f"loan_type {code}: in SQL result but not in reference")

    return rows, problems


def compare_denial_reasons(con, expected):
    problems = []
    rows = con.execute(DENIAL_REASONS_SQL).fetchall()
    # Reasons with no applications produce no SQL row; the reference lists them with 0.
    expected_nonzero = [(code, count) for code, count in expected["reasons"].items() if count]
    actual = [(str(code), count) for code, _, count in rows]
    if actual != expected_nonzero:
        problems.append(f"denial reason counts/order differ:\n  SQL:       {actual}\n  reference: {expected_nonzero}")

    statuses = dict(con.execute(DENIAL_STATUS_SQL).fetchall())
    expected_statuses = {
        "reasons": expected["with_reasons"],
        "exempt": expected["exempt"],
        "not_applicable": expected["not_applicable"],
        "blank": expected["blank"],
    }
    for status, count in expected_statuses.items():
        if statuses.get(status, 0) != count:
            problems.append(f"denied applications with status {status!r}: {statuses.get(status, 0):,} != {count:,}")
    if sum(statuses.values()) != expected["records"]:
        problems.append(f"denied applications: {sum(statuses.values()):,} != {expected['records']:,}")

    return rows, statuses, problems


def main():
    if not DB_PATH.exists():
        raise SystemExit(f"{DB_PATH} not found; run scripts/build_db.py first")

    # The reference prints its own report; keep this output to the comparison.
    with contextlib.redirect_stdout(io.StringIO()):
        expected_amounts = reference_checks.check_loan_amounts()["originated"]
        expected_denials = reference_checks.check_denial_reasons()["denied"]

    con = duckdb.connect(str(DB_PATH), read_only=True)
    try:
        amount_rows, amount_problems = compare_loan_amounts(con, expected_amounts)
        denial_rows, statuses, denial_problems = compare_denial_reasons(con, expected_denials)
    finally:
        con.close()

    print("Average loan amount by loan type (originated loans only, action_taken = 1)")
    print(AVERAGE_LOAN_AMOUNT_SQL.strip())
    for _, label, count, mean, median in amount_rows:
        print(f"  {label}: loans={count:,}, mean=${mean:,.0f}, median=${median:,.0f}")
    print("  Amounts are published $10,000-bin midpoints.")
    print("  Result:", "MATCHES reference" if not amount_problems else "DIFFERS from reference")

    print("\nMain denial reasons (denied applications only, action_taken = 3)")
    print(DENIAL_REASONS_SQL.strip())
    for code, label, count in denial_rows:
        print(f"  {code} {label}: {count:,} applications")
    print(f"  Denied applications: {sum(statuses.values()):,}; "
          f"with at least one reason: {statuses.get('reasons', 0):,}; "
          f"exempt (1111): {statuses.get('exempt', 0):,}; "
          f"not applicable (10): {statuses.get('not_applicable', 0):,}; "
          f"blank: {statuses.get('blank', 0):,}")
    print("  An application can cite up to four reasons, so counts overlap.")
    print("  Result:", "MATCHES reference" if not denial_problems else "DIFFERS from reference")

    problems = amount_problems + denial_problems
    if problems:
        print("\nDifferences:")
        for problem in problems:
            print(" -", problem)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
