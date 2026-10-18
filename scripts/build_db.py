"""Build data/hmda.duckdb from the raw HMDA CSV.

Usage: .venv/bin/python scripts/build_db.py [--csv PATH] [--db PATH]

The CSV is only read. Every row is kept (including identical rows), and the build fails loudly
instead of repairing data that breaks a documented rule. The database is rebuilt from scratch into
a temporary file and moved into place only after every check passes.

Saved tables (the only tables the app database contains):
  applications          one typed row per CSV row; row_id = data row number in the CSV
  denial_reasons        one row per application per real reason (codes 1-9)
  *_labels              documented code labels

During the build, all 99 CSV columns are loaded as text into a temporary raw_lar table, verified
against the CSV and validated. It is not saved; the CSV itself remains the source for tracing.
"""
import argparse
import csv
import os
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CSV = ROOT / "data" / "raw" / "county_06037-06083.csv"
DEFAULT_DB = ROOT / "data" / "hmda.duckdb"

# Specific to this dataset: 2024 HMDA, Los Angeles + Santa Barbara counties
# (county_06037-06083.csv). Update it if the source file changes.
EXPECTED_ROW_COUNT = 208_881

DENIAL_COLUMNS = [f"denial_reason-{i}" for i in range(1, 5)]

# Labels from the FFIEC public LAR data fields page and the 2024 Filing Instructions Guide.
LOAN_TYPE_LABELS = {
    1: "Conventional",
    2: "FHA",
    3: "VA",
    4: "USDA RHS/FSA",
}
ACTION_TAKEN_LABELS = {
    1: "Loan originated",
    2: "Application approved but not accepted",
    3: "Application denied",
    4: "Application withdrawn by applicant",
    5: "File closed for incompleteness",
    6: "Purchased loan",
    7: "Preapproval request denied",
    8: "Preapproval request approved but not accepted",
}
DENIAL_REASON_LABELS = {
    1: "Debt-to-income ratio",
    2: "Employment history",
    3: "Credit history",
    4: "Collateral",
    5: "Insufficient cash (downpayment, closing costs)",
    6: "Unverifiable information",
    7: "Credit application incomplete",
    8: "Mortgage insurance denied",
    9: "Other",
}

SCHEMA = """
CREATE TABLE applications (
    row_id               INTEGER PRIMARY KEY,
    county_code          VARCHAR NOT NULL,
    action_taken         UTINYINT NOT NULL CHECK (action_taken BETWEEN 1 AND 8),
    loan_type            UTINYINT NOT NULL CHECK (loan_type BETWEEN 1 AND 4),
    loan_amount          BIGINT NOT NULL CHECK (loan_amount > 0 AND loan_amount % 10000 = 5000),
    denial_reason_status VARCHAR NOT NULL
        CHECK (denial_reason_status IN ('reasons', 'exempt', 'not_applicable', 'blank'))
);

CREATE TABLE denial_reasons (
    row_id      INTEGER NOT NULL REFERENCES applications (row_id),
    reason_code UTINYINT NOT NULL CHECK (reason_code BETWEEN 1 AND 9),
    slot        UTINYINT NOT NULL CHECK (slot BETWEEN 1 AND 4),
    PRIMARY KEY (row_id, reason_code)
);

CREATE TABLE loan_type_labels (code UTINYINT PRIMARY KEY, label VARCHAR NOT NULL);
CREATE TABLE action_taken_labels (code UTINYINT PRIMARY KEY, label VARCHAR NOT NULL);
CREATE TABLE denial_reason_labels (code UTINYINT PRIMARY KEY, label VARCHAR NOT NULL);
"""

SAVED_TABLES = {"applications", "denial_reasons", "loan_type_labels", "action_taken_labels",
                "denial_reason_labels"}


def fail_if_any(con, sql, message):
    """Run a query that selects offending rows; raise with a few examples if it returns any."""
    rows = con.execute(f"SELECT * FROM ({sql}) LIMIT 5").fetchall()
    if rows:
        raise ValueError(f"{message}. Examples: {rows}")


def load_raw(con, csv_path):
    # all_varchar keeps every value as written; the impossible nullstr keeps empty cells as ''
    # instead of NULL, so blanks stay distinguishable from 'NA'. parallel=false reads the file
    # in order; row order is still verified against Python's csv reader below. TEMP: never saved.
    con.execute(
        """
        CREATE TEMP TABLE raw_lar AS
        SELECT row_number() OVER () AS row_id, *
        FROM read_csv(?, header = true, all_varchar = true, nullstr = '\x01', parallel = false)
        """,
        [str(csv_path)],
    )


def verify_raw_matches_csv(con, csv_path):
    """Check raw_lar holds exactly the CSV's header, rows, values and order."""
    columns = [c for c in con.table("raw_lar").columns if c != "row_id"]

    with open(csv_path, newline="", encoding="utf-8") as file:
        reader = csv.reader(file)
        header = next(reader)
        if header != columns:
            raise ValueError("raw_lar columns differ from the CSV header")

        column_list = ", ".join(f'"{c}"' for c in columns)
        cursor = con.execute(f"SELECT row_id, {column_list} FROM raw_lar ORDER BY row_id")
        csv_rows = 0
        for line_number, csv_row in enumerate(reader, start=2):
            csv_rows += 1
            db_row = cursor.fetchone()
            if db_row is None:
                raise ValueError(f"raw_lar has fewer rows than the CSV (CSV line {line_number})")
            if db_row[0] != csv_rows or tuple(db_row[1:]) != tuple(csv_row):
                raise ValueError(f"raw_lar row {db_row[0]} does not match CSV line {line_number}")
        if cursor.fetchone() is not None:
            raise ValueError("raw_lar has more rows than the CSV")

    if csv_rows != EXPECTED_ROW_COUNT:
        raise ValueError(f"read {csv_rows:,} rows, expected {EXPECTED_ROW_COUNT:,} for this dataset")


def validate_raw(con):
    """Check the raw text against the documented rules before any cast."""
    fail_if_any(con, "SELECT row_id, action_taken FROM raw_lar "
                     "WHERE action_taken NOT IN ('1','2','3','4','5','6','7','8')",
                "unknown action_taken code")
    fail_if_any(con, "SELECT row_id, loan_type FROM raw_lar WHERE loan_type NOT IN ('1','2','3','4')",
                "unknown loan_type code")
    fail_if_any(con, "SELECT row_id, county_code FROM raw_lar WHERE NOT regexp_full_match(county_code, '[0-9]{5}')",
                "county_code is not a 5-digit FIPS code")
    # Amounts look like '1105000.0' or '1.0805E7'; they must be whole dollars.
    fail_if_any(con, "SELECT row_id, loan_amount FROM raw_lar "
                     "WHERE TRY_CAST(loan_amount AS DOUBLE) IS NULL "
                     "OR TRY_CAST(loan_amount AS DOUBLE) <> floor(TRY_CAST(loan_amount AS DOUBLE))",
                "loan_amount is missing, not a number, or not whole dollars")

    # One row per filled denial-reason slot.
    slot_names = ", ".join(f'"{c}"' for c in DENIAL_COLUMNS)
    con.execute(
        f"""
        CREATE TEMP TABLE reason_slots AS
        SELECT row_id, CAST(right(slot_name, 1) AS UTINYINT) AS slot, code
        FROM (UNPIVOT (SELECT row_id, {slot_names} FROM raw_lar)
              ON {slot_names} INTO NAME slot_name VALUE code)
        WHERE code <> ''
        """
    )
    fail_if_any(con, "SELECT row_id, slot, code FROM reason_slots "
                     "WHERE code NOT IN ('1','2','3','4','5','6','7','8','9','10','1111')",
                "unknown denial reason code")
    fail_if_any(con, "SELECT row_id FROM reason_slots GROUP BY row_id HAVING count(*) <> count(DISTINCT code)",
                "denial reason repeated within a row")
    fail_if_any(con, "SELECT row_id FROM reason_slots GROUP BY row_id "
                     "HAVING bool_or(code IN ('10','1111')) AND count(*) > 1",
                "code 10 or 1111 combined with other denial reasons")
    fail_if_any(con, "SELECT s.row_id, r.action_taken, s.code FROM reason_slots s JOIN raw_lar r USING (row_id) "
                     "WHERE s.code NOT IN ('10','1111') AND r.action_taken NOT IN ('3','7')",
                "real denial reason (1-9) on a row that is not a denial")


def load_typed(con):
    con.execute(
        """
        INSERT INTO applications
        SELECT
            r.row_id,
            r.county_code,
            CAST(r.action_taken AS UTINYINT),
            CAST(r.loan_type AS UTINYINT),
            CAST(CAST(r.loan_amount AS DOUBLE) AS BIGINT),
            CASE
                WHEN s.real_reasons > 0 THEN 'reasons'
                WHEN s.codes = ['1111'] THEN 'exempt'
                WHEN s.codes = ['10'] THEN 'not_applicable'
                ELSE 'blank'
            END
        FROM raw_lar r
        LEFT JOIN (
            SELECT row_id,
                   list(code ORDER BY slot) AS codes,
                   count(*) FILTER (WHERE code NOT IN ('10', '1111')) AS real_reasons
            FROM reason_slots
            GROUP BY row_id
        ) s USING (row_id)
        ORDER BY r.row_id
        """
    )
    con.execute(
        """
        INSERT INTO denial_reasons
        SELECT row_id, CAST(code AS UTINYINT), slot
        FROM reason_slots
        WHERE code NOT IN ('10', '1111')
        ORDER BY row_id, slot
        """
    )
    for table, labels in [
        ("loan_type_labels", LOAN_TYPE_LABELS),
        ("action_taken_labels", ACTION_TAKEN_LABELS),
        ("denial_reason_labels", DENIAL_REASON_LABELS),
    ]:
        con.executemany(f"INSERT INTO {table} VALUES (?, ?)", list(labels.items()))


def validate_typed(con):
    counts = con.execute(
        "SELECT (SELECT count(*) FROM raw_lar), (SELECT count(*) FROM applications)"
    ).fetchone()
    if counts != (EXPECTED_ROW_COUNT, EXPECTED_ROW_COUNT):
        raise ValueError(f"row counts raw_lar/applications {counts}, expected {EXPECTED_ROW_COUNT:,} each")
    fail_if_any(con, "SELECT a.row_id FROM applications a "
                     "WHERE (a.denial_reason_status = 'reasons') "
                     "<> EXISTS (SELECT 1 FROM denial_reasons d WHERE d.row_id = a.row_id)",
                "denial_reason_status disagrees with the denial_reasons table")


def validate_saved_tables(con):
    """The saved database must contain exactly the approved tables (no raw_lar, no views)."""
    saved = {name for (name,) in con.execute(
        "SELECT table_name FROM duckdb_tables() WHERE NOT temporary "
        "UNION ALL SELECT view_name FROM duckdb_views() WHERE NOT temporary AND NOT internal"
    ).fetchall()}
    if saved != SAVED_TABLES:
        raise ValueError(f"saved tables {sorted(saved)} differ from {sorted(SAVED_TABLES)}")


def build(csv_path, db_path):
    # Not "<db>.tmp": DuckDB uses that name as the default spill directory for <db>, so a build
    # could collide with an app connection that spills to disk.
    tmp_path = db_path.with_name(db_path.name + ".building")
    tmp_wal = tmp_path.with_name(tmp_path.name + ".wal")
    tmp_path.unlink(missing_ok=True)
    tmp_wal.unlink(missing_ok=True)

    con = duckdb.connect(str(tmp_path))
    try:
        load_raw(con, csv_path)
        verify_raw_matches_csv(con, csv_path)
        validate_raw(con)
        con.execute(SCHEMA)
        load_typed(con)
        validate_typed(con)
        summary = con.execute(
            """
            SELECT (SELECT count(*) FROM applications),
                   (SELECT count(*) FROM denial_reasons),
                   (SELECT count(*) FROM applications WHERE denial_reason_status = 'exempt')
            """
        ).fetchone()
        con.execute("DROP TABLE reason_slots")
        con.execute("DROP TABLE raw_lar")
        validate_saved_tables(con)
        con.execute("CHECKPOINT")
    except BaseException:
        con.close()
        tmp_path.unlink(missing_ok=True)
        tmp_wal.unlink(missing_ok=True)
        raise
    con.close()

    os.replace(tmp_path, db_path)
    print(f"Built {db_path.relative_to(ROOT) if db_path.is_relative_to(ROOT) else db_path}: "
          f"{summary[0]:,} applications, {summary[1]:,} denial-reason rows, "
          f"{summary[2]:,} exempt (1111) rows")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--csv", type=Path, default=DEFAULT_CSV)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    args = parser.parse_args()
    build(args.csv.resolve(), args.db.resolve())


if __name__ == "__main__":
    main()
