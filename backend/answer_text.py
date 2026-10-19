"""Plain-language summaries written by code from executed result rows, never by the model.

Each summarize_* function takes the result columns and rows, the verified population and whether
the result was truncated, and returns the summary text. It raises ValueError when the result does
not have the shape its wording assumes; the pipeline then keeps the table with a note instead.

population_codes is the tuple of verified action_taken codes, or None for all records.
"""

COUNT_COLUMN = "record_count"
# Names a count summary accepts for its count column; a result with more than one is ambiguous.
COUNT_COLUMNS = (COUNT_COLUMN, "application_count")
LOAN_AMOUNT_COLUMNS = frozenset({
    "mean_loan_amount",
    "median_loan_amount",
    COUNT_COLUMN,
})

ACTION_LABELS = {
    1: "loan originated",
    2: "application approved but not accepted",
    3: "application denied",
    4: "application withdrawn by applicant",
    5: "file closed for incompleteness",
    6: "purchased loan",
    7: "preapproval request denied",
    8: "preapproval request approved but not accepted",
}
# Populations with a plain name: scope text, singular noun, plural noun.
NAMED_POPULATIONS = {
    (1,): ("originated loans (action_taken = 1)", "originated loan", "originated loans"),
    (1, 2, 3, 4, 5): ("applications (action_taken 1-5)", "application", "applications"),
    (3,): ("denied applications (action_taken = 3)", "denied application", "denied applications"),
    (6,): ("purchased loans (action_taken = 6)", "purchased loan", "purchased loans"),
}
# Populations whose loan_amount is always the loan amount, not the amount applied for.
LOAN_AMOUNT_POPULATIONS = {(1,), (6,)}

INCOMPLETE = "Only part of the query result is shown; this summary is incomplete."
BIN_MIDPOINTS = ("Amounts use published $10,000-bin midpoints, so these statistics "
                 "approximate the underlying loan amounts.")


def _population(population_codes):
    """(scope text, singular noun, plural noun) for the verified population."""
    if population_codes is None:
        return "all records (every action_taken code)", "record", "records"
    codes = tuple(sorted(set(population_codes)))
    if not codes or not set(codes) <= set(ACTION_LABELS):
        raise ValueError("The summary needs a verified action_taken population.")
    if codes in NAMED_POPULATIONS:
        return NAMED_POPULATIONS[codes]
    labels = "; ".join(ACTION_LABELS[code] for code in codes)
    condition = f"= {codes[0]}" if len(codes) == 1 else ", ".join(map(str, codes))
    return f"records with action_taken {condition} ({labels})", "record", "records"


def _with_truncation(lines, truncated):
    """Join the summary lines; every summary of a truncated result ends with the warning."""
    return "\n".join(lines + [INCOMPLETE] if truncated else lines)


def _scope_line(scope):
    return f"Record scope: {scope}. Other query filters are shown in the SQL."


def _whole_count(value, column=COUNT_COLUMN):
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError(f"Every row needs a whole-number {column} of 0 or more.")
    return value


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_helper(column, rows, index):
    """Integer code or sort columns repeat a label or only order the rows; they are not shown."""
    name = column.lower()
    if not (name == "code" or name.endswith("_code") or name.startswith("sort")):
        return False
    values = [row[index] for row in rows if row[index] is not None]
    # At least one integer: an empty or all-NULL column could be a missing label, not a helper.
    return bool(values) and all(isinstance(value, int) and not isinstance(value, bool) for value in values)


def _groups(columns, rows, metric_columns):
    """(group column names, one key per row) from the text columns that label each row.

    Raises ValueError for any other column (an unexplained number could be read as a metric)
    and for keys that repeat (rows a reader could not tell apart).
    """
    group_indexes = []
    for index, column in enumerate(columns):
        if column in metric_columns or _is_helper(column, rows, index):
            continue
        values = [row[index] for row in rows]
        if not all(isinstance(value, str) for value in values):
            raise ValueError(f"{column} must hold text labels, not codes or numbers.")
        group_indexes.append(index)

    keys = [", ".join(row[index] for index in group_indexes) for row in rows]
    if not group_indexes and len(rows) > 1:
        raise ValueError("The result has more than one row and no labels to tell them apart.")
    if len(set(keys)) != len(keys):
        raise ValueError("The result has more than one row for the same group.")
    return [columns[index] for index in group_indexes], keys


def summarize_loan_amounts(columns, rows, population_codes, truncated=False):
    """Mean, median and count of loan_amount, overall or for each labelled group."""
    if not LOAN_AMOUNT_COLUMNS.issubset(columns):
        raise ValueError("The result is missing columns needed for this summary.")
    scope, singular, plural = _population(population_codes)
    group_columns, keys = _groups(columns, rows, LOAN_AMOUNT_COLUMNS)
    if not rows:
        return _with_truncation([f"No matching {plural} were found."], truncated)

    sentences = [_scope_line(scope)]
    for key, row in zip(keys, rows):
        record = dict(zip(columns, row))
        label = key or f"All matching {plural}"
        count = _whole_count(record[COUNT_COLUMN])
        average = record["mean_loan_amount"]
        median = record["median_loan_amount"]

        if count == 0:
            sentences.append(f"{label}: no matching {plural}.")
            continue

        if average is None or median is None:
            raise ValueError("A nonempty group has missing loan amount statistics.")
        if not (_is_number(average) and _is_number(median)):
            raise ValueError("Loan amount statistics must be numbers.")

        sentences.append(
            f"{label}: mean loan amount ${average:,.0f}, "
            f"median ${median:,.0f}, across {count:,} {singular if count == 1 else plural}."
        )

    sentences.append(BIN_MIDPOINTS)
    if population_codes is None or tuple(sorted(set(population_codes))) not in LOAN_AMOUNT_POPULATIONS:
        sentences.append("Depending on action_taken, an amount is the loan amount or the amount applied for.")

    return _with_truncation(sentences, truncated)


def summarize_counts(columns, rows, population_codes, truncated=False):
    """One count, or one count per labelled group, from a record_count or application_count column.

    The wording comes from the verified population, not from the column name.
    """
    present = [name for name in COUNT_COLUMNS if name in columns]
    if not present:
        raise ValueError("The result is missing columns needed for this summary.")
    if len(present) > 1:
        raise ValueError(f"The result has more than one count column ({', '.join(present)}), "
                         "so which count to report is unclear.")
    count_column = present[0]
    scope, singular, plural = _population(population_codes)
    group_columns, keys = _groups(columns, rows, {count_column})
    counts = [_whole_count(dict(zip(columns, row))[count_column], count_column) for row in rows]

    if not group_columns:
        # A count without GROUP BY always returns exactly one row, even when it is 0.
        if not rows:
            raise ValueError("A single count needs exactly one row.")
        lines = [_scope_line(scope), f"Matching {plural}: {counts[0]:,}."]
    elif not rows:
        lines = [f"No matching {plural} were found."]
    else:
        lines = [_scope_line(scope), f"By {' and '.join(group_columns)}:"]
        lines += [f"{key}: {count:,} {singular if count == 1 else plural}." for key, count in zip(keys, counts)]
    return _with_truncation(lines, truncated)


DENIAL_COLUMNS = frozenset({
    "row_type",
    "label",
    COUNT_COLUMN,
})
NO_REASON_STATUSES = frozenset({"exempt", "not_applicable", "blank"})
# Verified populations the denial summary describes, and the scope line for each. Denial reasons
# are reported only for denied applications (3) and denied preapproval requests (7).
DENIAL_POPULATIONS = {
    (3,): "Denied applications only (action_taken = 3).",
    (7,): "Denied preapproval requests only (action_taken = 7).",
    (3, 7): "Denied applications and denied preapproval requests (action_taken 3 and 7).",
}


def summarize_denial_reasons(columns, rows, population_codes, truncated=False):
    scope = None if population_codes is None else DENIAL_POPULATIONS.get(tuple(sorted(set(population_codes))))
    if scope is None:
        raise ValueError("Only denied applications (action 3), denied preapproval requests (action 7), "
                         "or both are supported.")

    if not DENIAL_COLUMNS.issubset(columns):
        raise ValueError("The result is missing columns needed for this summary.")
    #a cut-off result could be missing the total or some reasons
    if truncated:
        raise ValueError("The result was truncated, so a summary would be incomplete.")

    reasons = []
    statuses = {}
    totals = []

    for row in rows:
        record = dict(zip(columns, row))
        kind = record["row_type"]
        label = record["label"]
        count = _whole_count(record[COUNT_COLUMN])

        if kind == "reason":
            if not isinstance(label, str):
                raise ValueError("Reason rows need text labels.")
            reasons.append((label, count))
        elif kind == "no_reason_status":
            if label in statuses:
                raise ValueError(f"The result has more than one row for status {label!r}.")
            statuses[label] = count
        elif kind == "total":
            totals.append(count)
        else:
            #never drop rows silently
            raise ValueError(f"Unexpected row_type {kind!r}.")

    if len(totals) != 1:
        raise ValueError("The result needs exactly one total row.")
    total = totals[0]

    if set(statuses) != NO_REASON_STATUSES:
        raise ValueError("Missing or unexpected reporting statuses.")

    reason_labels = [label for label, _ in reasons]
    if len(set(reason_labels)) != len(reason_labels):
        raise ValueError("The result has more than one row for a denial reason.")

    #every count is of records within the total
    if any(count > total for _, count in reasons) or sum(statuses.values()) > total:
        raise ValueError("Reason or status counts exceed the total, so the result is inconsistent.")

    #main reasons first, whatever order the SQL used; ties keep the SQL's order
    reasons.sort(key=lambda reason: -reason[1])

    lines = [
        f"{scope} Other filters are shown in the SQL.",
        f"Total matching denied records: {total:,}",
    ]

    for label, count in reasons:
        lines.append(f"{label}: {count:,} {'record' if count == 1 else 'records'}.")

    lines.append(
        f"Without reported reasons: {statuses['exempt']:,} exempt, "
        f"{statuses['not_applicable']:,} not applicable, "
        f"{statuses['blank']:,} blank."
    )
    lines.append(
        "A record can cite several reasons, so reason counts overlap."
    )

    return "\n".join(lines)
