LOAN_AMOUNT_COLUMNS = frozenset({
    "loan_type",
    "mean_loan_amount",
    "median_loan_amount",
    "record_count",
})


def summarize_loan_amounts(columns, rows, population_codes, truncated=False):
    #only describe originations when the pipeline verified that population
    if set(population_codes) != {1}:
        raise ValueError("This summary currently supports originated loans only.")

    if not LOAN_AMOUNT_COLUMNS.issubset(columns):
        raise ValueError("The result is missing columns needed for this summary.")
    if not rows:
        return "No matching originated loans were found."

    #one row per loan type, labelled with text: anything else would read as a per-type answer
    labels = [dict(zip(columns, row))["loan_type"] for row in rows]
    if not all(isinstance(label, str) for label in labels):
        raise ValueError("loan_type must hold loan type labels, not codes.")
    if len(set(labels)) != len(labels):
        raise ValueError("The result has more than one row for a loan type.")

    sentences = [
        "Record scope: originated loans (action_taken = 1). "
        "Other query filters are shown in the SQL."
    ]

    for row in rows:
        record = dict(zip(columns, row))
        label = record["loan_type"]
        count = record["record_count"]
        average = record["mean_loan_amount"]
        median = record["median_loan_amount"]

        if count == 0:
            sentences.append(f"{label}: no matching originated loans.")
            continue

        if average is None or median is None:
            raise ValueError("A nonempty group has missing loan amount statistics.")

        sentences.append(
            f"{label}: mean loan amount ${average:,.0f}, "
            f"median ${median:,.0f}, across {count:,} originated loans."
        )

    sentences.append(
        "Amounts use published $10,000-bin midpoints, so these statistics "
        "approximate the underlying loan amounts."
    )

    if truncated:
        sentences.append(
            "Only part of the query result is shown; this summary is incomplete."
        )

    return "\n".join(sentences)


DENIAL_COLUMNS = frozenset({
    "row_type",
    "label",
    "record_count",
})
NO_REASON_STATUSES = frozenset({"exempt", "not_applicable", "blank"})


def summarize_denial_reasons(columns, rows, population_codes, truncated=False):
    if set(population_codes) != {3}:
        raise ValueError("Only denied applications (action 3) are supported.")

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
        count = record["record_count"]

        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            raise ValueError("Every row needs a whole-number record_count of 0 or more.")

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
        "Denied applications only (action_taken = 3). "
        "Other filters are shown in the SQL.",
        f"Total matching denied records: {total:,}",
    ]

    for label, count in reasons:
        lines.append(f"{label}: {count:,} records.")

    lines.append(
        f"Without reported reasons: {statuses['exempt']:,} exempt, "
        f"{statuses['not_applicable']:,} not applicable, "
        f"{statuses['blank']:,} blank."
    )
    lines.append(
        "A record can cite several reasons, so reason counts overlap."
    )

    return "\n".join(lines)