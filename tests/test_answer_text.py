"""Tests for backend/answer_text.py (no database needed)."""
import pytest

from answer_text import summarize_denial_reasons, summarize_loan_amounts

COLUMNS = ["loan_type", "loan_type_code", "mean_loan_amount", "median_loan_amount", "record_count"]
ROWS = [
    ("Conventional", 1, 671327.4641906811, 455000.0, 88315),
    ("USDA RHS/FSA", 4, 241875.0, 245000.0, 16),
]


def test_summary_lines_come_from_the_rows():
    lines = summarize_loan_amounts(COLUMNS, ROWS, (1,)).splitlines()
    assert lines[0] == "Record scope: originated loans (action_taken = 1). Other query filters are shown in the SQL."
    assert lines[1] == "Conventional: mean loan amount $671,327, median $455,000, across 88,315 originated loans."
    assert lines[2] == "USDA RHS/FSA: mean loan amount $241,875, median $245,000, across 16 originated loans."
    assert "$10,000-bin midpoints" in lines[3]
    assert len(lines) == 4


def test_column_order_does_not_matter():
    columns = list(reversed(COLUMNS))
    rows = [tuple(reversed(row)) for row in ROWS]
    assert summarize_loan_amounts(columns, rows, (1,)) == summarize_loan_amounts(COLUMNS, ROWS, (1,))


@pytest.mark.parametrize("codes", [(), (3,), (1, 3)])
def test_only_originated_loans(codes):
    with pytest.raises(ValueError, match="originated loans only"):
        summarize_loan_amounts(COLUMNS, ROWS, codes)


def test_missing_columns():
    with pytest.raises(ValueError, match="missing columns"):
        summarize_loan_amounts(["loan_type", "loans"], [("FHA", 1)], (1,))


def test_no_rows():
    assert summarize_loan_amounts(COLUMNS, [], (1,)) == "No matching originated loans were found."


def test_zero_count_group():
    text = summarize_loan_amounts(COLUMNS, [("VA", 3, None, None, 0)], (1,))
    assert "VA: no matching originated loans." in text


def test_missing_statistics_in_nonempty_group():
    with pytest.raises(ValueError, match="missing loan amount statistics"):
        summarize_loan_amounts(COLUMNS, [("VA", 3, None, 655000.0, 10)], (1,))


def test_rejects_more_than_one_row_per_loan_type():
    rows = [("Conventional", 1, 672412.0, 455000.0, 84414), ("Conventional", 1, 647861.0, 415000.0, 3901)]
    with pytest.raises(ValueError, match="more than one row for a loan type"):
        summarize_loan_amounts(COLUMNS, rows, (1,))


def test_rejects_codes_in_place_of_labels():
    rows = [(1, 1, 671327.46, 455000.0, 88315)]
    with pytest.raises(ValueError, match="labels, not codes"):
        summarize_loan_amounts(COLUMNS, rows, (1,))


def test_truncated_result_is_flagged():
    text = summarize_loan_amounts(COLUMNS, ROWS, (1,), truncated=True)
    assert text.endswith("this summary is incomplete.")


# --- Denial reasons --------------------------------------------------------------------------

DENIAL_COLUMNS = ["row_type", "sort_group", "reason_code", "label", "record_count"]
DENIAL_ROWS = [
    ("reason", 1, 1, "Debt-to-income ratio", 17133),
    ("reason", 1, 3, "Credit history", 7309),
    ("reason", 1, 8, "Mortgage insurance denied", 10),
    ("no_reason_status", 2, None, "exempt", 156),
    ("no_reason_status", 2, None, "blank", 0),
    ("no_reason_status", 2, None, "not_applicable", 0),
    ("total", 3, None, "total denied applications", 39848),
]


def test_denial_summary_lines_come_from_the_rows():
    assert summarize_denial_reasons(DENIAL_COLUMNS, DENIAL_ROWS, (3,)).splitlines() == [
        "Denied applications only (action_taken = 3). Other filters are shown in the SQL.",
        "Total matching denied records: 39,848",
        "Debt-to-income ratio: 17,133 records.",
        "Credit history: 7,309 records.",
        "Mortgage insurance denied: 10 records.",
        "Without reported reasons: 156 exempt, 0 not applicable, 0 blank.",
        "A record can cite several reasons, so reason counts overlap.",
    ]


def test_denial_reasons_are_ranked_whatever_the_sql_order():
    shuffled = [DENIAL_ROWS[2], DENIAL_ROWS[0], DENIAL_ROWS[1]] + DENIAL_ROWS[3:]
    assert summarize_denial_reasons(DENIAL_COLUMNS, shuffled, (3,)) == \
        summarize_denial_reasons(DENIAL_COLUMNS, DENIAL_ROWS, (3,))


def test_denial_ties_keep_the_sql_order():
    rows = [("reason", 1, 2, "B", 5), ("reason", 1, 1, "A", 5)] + DENIAL_ROWS[3:]
    lines = summarize_denial_reasons(DENIAL_COLUMNS, rows, (3,)).splitlines()
    assert lines[2:4] == ["B: 5 records.", "A: 5 records."]


def test_denial_summary_with_no_reasons():
    rows = [("no_reason_status", 2, None, s, 0) for s in ("exempt", "not_applicable", "blank")]
    rows.append(("total", 3, None, "total", 0))
    lines = summarize_denial_reasons(DENIAL_COLUMNS, rows, (3,)).splitlines()
    assert lines[1] == "Total matching denied records: 0"
    assert lines[2] == "Without reported reasons: 0 exempt, 0 not applicable, 0 blank."


@pytest.mark.parametrize("codes", [(), (1,), (3, 7)])
def test_denial_summary_only_for_denied_applications(codes):
    with pytest.raises(ValueError, match="Only denied applications"):
        summarize_denial_reasons(DENIAL_COLUMNS, DENIAL_ROWS, codes)


def replace_row(index, row):
    rows = list(DENIAL_ROWS)
    rows[index] = row
    return rows


@pytest.mark.parametrize("columns, rows, message", [
    (["row_type", "label", "records"], [("total", "t", 1)], "missing columns"),
    (DENIAL_COLUMNS, DENIAL_ROWS[:-1], "exactly one total row"),
    (DENIAL_COLUMNS, DENIAL_ROWS + [("total", 3, None, "again", 1)], "exactly one total row"),
    (DENIAL_COLUMNS, DENIAL_ROWS + [("subtotal", 2, None, "x", 1)], "Unexpected row_type 'subtotal'"),
    (DENIAL_COLUMNS, DENIAL_ROWS[:4] + DENIAL_ROWS[5:], "Missing or unexpected reporting statuses"),
    (DENIAL_COLUMNS, DENIAL_ROWS + [("no_reason_status", 2, None, "unknown", 0)],
     "Missing or unexpected reporting statuses"),
    (DENIAL_COLUMNS, DENIAL_ROWS + [("no_reason_status", 2, None, "exempt", 156)],
     "more than one row for status 'exempt'"),
    (DENIAL_COLUMNS, [DENIAL_ROWS[0]] + DENIAL_ROWS, "more than one row for a denial reason"),
    (DENIAL_COLUMNS, replace_row(0, ("reason", 1, 1, "Debt-to-income ratio", None)), "whole-number record_count"),
    (DENIAL_COLUMNS, replace_row(0, ("reason", 1, 1, "Debt-to-income ratio", -1)), "whole-number record_count"),
    (DENIAL_COLUMNS, replace_row(0, ("reason", 1, 1, "Debt-to-income ratio", 17133.0)), "whole-number record_count"),
    (DENIAL_COLUMNS, replace_row(0, ("reason", 1, 1, None, 17133)), "text labels"),
    (DENIAL_COLUMNS, replace_row(0, ("reason", 1, 1, "Debt-to-income ratio", 40000)), "exceed the total"),
    (DENIAL_COLUMNS, replace_row(3, ("no_reason_status", 2, None, "exempt", 40000)), "exceed the total"),
])
def test_denial_summary_rejects_inconsistent_results(columns, rows, message):
    with pytest.raises(ValueError, match=message):
        summarize_denial_reasons(columns, rows, (3,))


def test_denial_summary_refuses_truncated_results():
    with pytest.raises(ValueError, match="truncated"):
        summarize_denial_reasons(DENIAL_COLUMNS, DENIAL_ROWS, (3,), truncated=True)
