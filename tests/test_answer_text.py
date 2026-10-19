"""Tests for backend/answer_text.py (no database needed)."""
import pytest

from answer_text import summarize_counts, summarize_denial_reasons, summarize_loan_amounts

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


@pytest.mark.parametrize("codes", [(), (0,), (9,)])
def test_needs_a_verified_population(codes):
    with pytest.raises(ValueError, match="verified action_taken population"):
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
    with pytest.raises(ValueError, match="more than one row for the same group"):
        summarize_loan_amounts(COLUMNS, rows, (1,))


def test_rejects_codes_in_place_of_labels():
    rows = [(1, 1, 671327.46, 455000.0, 88315)]
    with pytest.raises(ValueError, match="labels, not codes"):
        summarize_loan_amounts(COLUMNS, rows, (1,))


def test_truncated_result_is_flagged():
    text = summarize_loan_amounts(COLUMNS, ROWS, (1,), truncated=True)
    assert text.endswith("this summary is incomplete.")



# --- Loan amounts for other populations ------------------------------------------------------

ALL_RECORDS_ROWS = [("Conventional", 1, 601431.6196903533, 375000.0, 181368),
                    ("USDA RHS/FSA", 4, 233275.8620689655, 245000.0, 29)]


def test_all_records_population():
    lines = summarize_loan_amounts(COLUMNS, ALL_RECORDS_ROWS, None).splitlines()
    assert lines == [
        "Record scope: all records (every action_taken code). Other query filters are shown in the SQL.",
        "Conventional: mean loan amount $601,432, median $375,000, across 181,368 records.",
        "USDA RHS/FSA: mean loan amount $233,276, median $245,000, across 29 records.",
        "Amounts use published $10,000-bin midpoints, so these statistics approximate the underlying loan amounts.",
        "Depending on action_taken, an amount is the loan amount or the amount applied for.",
    ]


def test_population_without_a_plain_name_lists_its_codes():
    lines = summarize_loan_amounts(COLUMNS, ROWS, (7, 3)).splitlines()
    assert lines[0] == ("Record scope: records with action_taken 3, 7 (application denied; preapproval request "
                        "denied). Other query filters are shown in the SQL.")
    assert lines[-1] == "Depending on action_taken, an amount is the loan amount or the amount applied for."


def test_purchased_loans_have_no_applied_for_caveat():
    text = summarize_loan_amounts(COLUMNS, ROWS, (6,))
    assert text.startswith("Record scope: purchased loans (action_taken = 6).")
    assert "applied for" not in text


def test_overall_statistics_without_groups():
    columns = ["mean_loan_amount", "median_loan_amount", "record_count"]
    lines = summarize_loan_amounts(columns, [(538500.0, 555000.0, 380)], (1,)).splitlines()
    assert lines[1] == "All matching originated loans: mean loan amount $538,500, median $555,000, across 380 originated loans."


def test_single_loan_uses_the_singular():
    text = summarize_loan_amounts(COLUMNS, [("VA", 3, 655000.0, 655000.0, 1)], (1,))
    assert "across 1 originated loan." in text


def test_groups_with_several_label_columns():
    columns = ["loan_type", "county_code", "mean_loan_amount", "median_loan_amount", "record_count"]
    rows = [("FHA", "06037", 625000.0, 605000.0, 8748), ("FHA", "06083", 538500.0, 555000.0, 380)]
    lines = summarize_loan_amounts(columns, rows, (1,)).splitlines()
    assert lines[1].startswith("FHA, 06037: mean loan amount $625,000")
    assert lines[2].startswith("FHA, 06083: mean loan amount $538,500")


@pytest.mark.parametrize("columns, rows, message", [
    # an unexplained number could be read as one of the statistics
    (COLUMNS + ["max_loan_amount"], [ROWS[0] + (438005000.0,)], "max_loan_amount must hold text labels"),
    # two unlabelled rows cannot be told apart
    (["mean_loan_amount", "median_loan_amount", "record_count"], [(1.0, 1.0, 1), (2.0, 2.0, 2)], "no labels"),
    (COLUMNS, [("VA", 3, "655000", 655000.0, 10)], "must be numbers"),
    (COLUMNS, [("VA", 3, 655000.0, 655000.0, 10.0)], "whole-number record_count"),
])
def test_loan_amounts_fall_back_when_meaning_is_unclear(columns, rows, message):
    with pytest.raises(ValueError, match=message):
        summarize_loan_amounts(columns, rows, (1,))


# --- Counts ------------------------------------------------------------------------------------

def test_single_count():
    assert summarize_counts(["record_count"], [(208881,)], None).splitlines() == [
        "Record scope: all records (every action_taken code). Other query filters are shown in the SQL.",
        "Matching records: 208,881.",
    ]


def test_single_count_names_the_population():
    assert summarize_counts(["record_count"], [(189813,)], (5, 4, 3, 2, 1)).splitlines()[1] == \
        "Matching applications: 189,813."


def test_application_count_is_accepted_for_counts():
    single = summarize_counts(["application_count"], [(189813,)], (1, 2, 3, 4, 5))
    assert single == summarize_counts(["record_count"], [(189813,)], (1, 2, 3, 4, 5))
    grouped = summarize_counts(["county_code", "application_count"], [("06037", 181532), ("06083", 8281)],
                               (1, 2, 3, 4, 5))
    assert grouped.splitlines()[1:] == ["By county_code:", "06037: 181,532 applications.", "06083: 8,281 applications."]


def test_application_count_wording_follows_the_population():
    # The column name does not decide the wording; the verified population does.
    assert summarize_counts(["application_count"], [(208881,)], None).splitlines()[1] == "Matching records: 208,881."


@pytest.mark.parametrize("columns, row", [
    (["record_count", "application_count"], (189813, 189813)),
    (["county_code", "application_count", "record_count"], ("06037", 181532, 181532)),
])
def test_both_count_columns_keep_the_table(columns, row):
    with pytest.raises(ValueError, match="more than one count column"):
        summarize_counts(columns, [row], (1, 2, 3, 4, 5))


def test_application_count_must_be_a_whole_number():
    with pytest.raises(ValueError, match="whole-number application_count"):
        summarize_counts(["application_count"], [(1.5,)], (1, 2, 3, 4, 5))


def test_application_count_is_not_a_loan_amount_count():
    # Loan amount summaries still need record_count; other numbers next to a count fall back.
    columns = ["mean_loan_amount", "median_loan_amount", "application_count"]
    with pytest.raises(ValueError, match="missing columns"):
        summarize_loan_amounts(columns, [(538500.0, 555000.0, 380)], (1,))
    with pytest.raises(ValueError, match="mean_loan_amount must hold text labels"):
        summarize_counts(columns, [(538500.0, 555000.0, 380)], (1,))


def test_zero_is_reported_explicitly():
    assert summarize_counts(["record_count"], [(0,)], (1,)).splitlines()[1] == "Matching originated loans: 0."


def test_grouped_counts():
    rows = [("06037", 95267), ("06083", 4538)]
    assert summarize_counts(["county_code", "record_count"], rows, (1,)).splitlines() == [
        "Record scope: originated loans (action_taken = 1). Other query filters are shown in the SQL.",
        "By county_code:",
        "06037: 95,267 originated loans.",
        "06083: 4,538 originated loans.",
    ]


def test_grouped_counts_skip_integer_helper_columns():
    columns = ["loan_type", "loan_type_code", "record_count", "sort_order"]
    rows = [("Conventional", 1, 88315, 1), ("USDA RHS/FSA", 4, 1, 2)]
    lines = summarize_counts(columns, rows, (2, 4)).splitlines()
    assert lines[0].startswith("Record scope: records with action_taken 2, 4 (application approved but not "
                               "accepted; application withdrawn by applicant).")
    assert lines[1:] == ["By loan_type:", "Conventional: 88,315 records.", "USDA RHS/FSA: 1 record."]


def test_grouped_counts_with_no_rows():
    assert summarize_counts(["county_code", "record_count"], [], (6,)) == "No matching purchased loans were found."


@pytest.mark.parametrize("summarize, columns, rows", [
    (summarize_counts, ["record_count"], [(208881,)]),                      # single count
    (summarize_counts, ["county_code", "record_count"], [("06037", 1)]),    # grouped counts
    (summarize_counts, ["county_code", "record_count"], []),                # grouped, no rows
    (summarize_loan_amounts, COLUMNS, ROWS),                                # loan amounts by group
    (summarize_loan_amounts, ["mean_loan_amount", "median_loan_amount", "record_count"],
     [(538500.0, 555000.0, 380)]),                                          # overall loan amounts
    (summarize_loan_amounts, COLUMNS, []),                                  # loan amounts, no rows
])
def test_every_truncated_result_gets_the_warning(summarize, columns, rows):
    complete = summarize(columns, rows, (1,))
    truncated = summarize(columns, rows, (1,), truncated=True)
    assert truncated == complete + "\nOnly part of the query result is shown; this summary is incomplete."


@pytest.mark.parametrize("columns, rows, message", [
    (["n"], [(208881,)], "missing columns"),
    # sum(loan_amount) is an integer too; it must not pass as a label or a second count
    (["county_code", "record_count", "total_amount"], [("06037", 199965, 120653735000)],
     "total_amount must hold text labels"),
    (["loan_type", "record_count"], [(1, 88315)], "loan_type must hold text labels"),
    (["county_code", "record_count"], [(None, 5)], "county_code must hold text labels"),
    (["county_code", "record_count"], [("06037", 5), ("06037", 6)], "more than one row for the same group"),
    (["record_count"], [(5,), (6,)], "no labels"),
    (["record_count"], [], "exactly one row"),
    (["record_count"], [(5.0,)], "whole-number record_count"),
    (["record_count"], [(-1,)], "whole-number record_count"),
])
def test_counts_fall_back_when_meaning_is_unclear(columns, rows, message):
    with pytest.raises(ValueError, match=message):
        summarize_counts(columns, rows, (1,))


@pytest.mark.parametrize("codes", [(), (0,)])
def test_counts_need_a_verified_population(codes):
    with pytest.raises(ValueError, match="verified action_taken population"):
        summarize_counts(["record_count"], [(1,)], codes)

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


def test_denial_reason_cited_once_uses_the_singular():
    rows = [("reason", 1, 1, "Debt-to-income ratio", 2), ("reason", 1, 8, "Mortgage insurance denied", 1)]
    lines = summarize_denial_reasons(DENIAL_COLUMNS, rows + DENIAL_ROWS[3:], (3,)).splitlines()
    assert lines[2:4] == ["Debt-to-income ratio: 2 records.", "Mortgage insurance denied: 1 record."]


def test_denial_summary_with_no_reasons():
    rows = [("no_reason_status", 2, None, s, 0) for s in ("exempt", "not_applicable", "blank")]
    rows.append(("total", 3, None, "total", 0))
    lines = summarize_denial_reasons(DENIAL_COLUMNS, rows, (3,)).splitlines()
    assert lines[1] == "Total matching denied records: 0"
    assert lines[2] == "Without reported reasons: 0 exempt, 0 not applicable, 0 blank."


@pytest.mark.parametrize("codes", [None, (), (1,), (3, 8), (1, 3), (3, 7, 8)])
def test_denial_summary_only_for_denied_populations(codes):
    with pytest.raises(ValueError, match="Only denied applications .* denied preapproval requests"):
        summarize_denial_reasons(DENIAL_COLUMNS, DENIAL_ROWS, codes)


@pytest.mark.parametrize("codes, scope_line", [
    ((3,), "Denied applications only (action_taken = 3). Other filters are shown in the SQL."),
    ((7,), "Denied preapproval requests only (action_taken = 7). Other filters are shown in the SQL."),
    ((3, 7), "Denied applications and denied preapproval requests (action_taken 3 and 7). "
             "Other filters are shown in the SQL."),
    ((7, 3), "Denied applications and denied preapproval requests (action_taken 3 and 7). "
             "Other filters are shown in the SQL."),
])
def test_denial_summary_names_the_verified_population(codes, scope_line):
    lines = summarize_denial_reasons(DENIAL_COLUMNS, DENIAL_ROWS, codes).splitlines()
    assert lines[0] == scope_line
    # Everything after the scope line comes from the rows and is the same for each population.
    assert lines[1:] == summarize_denial_reasons(DENIAL_COLUMNS, DENIAL_ROWS, (3,)).splitlines()[1:]


@pytest.mark.parametrize("codes", [(7,), (3, 7)])
def test_new_denial_populations_keep_the_checks(codes):
    with pytest.raises(ValueError, match="exactly one total row"):
        summarize_denial_reasons(DENIAL_COLUMNS, DENIAL_ROWS[:-1], codes)
    with pytest.raises(ValueError, match="Missing or unexpected reporting statuses"):
        summarize_denial_reasons(DENIAL_COLUMNS, DENIAL_ROWS[:4] + DENIAL_ROWS[5:], codes)
    with pytest.raises(ValueError, match="exceed the total"):
        summarize_denial_reasons(DENIAL_COLUMNS, replace_row(0, ("reason", 1, 1, "Debt-to-income ratio", 40000)), codes)
    with pytest.raises(ValueError, match="truncated"):
        summarize_denial_reasons(DENIAL_COLUMNS, DENIAL_ROWS, codes, truncated=True)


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
