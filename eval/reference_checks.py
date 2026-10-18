"""Independent reference values for the evaluation, computed straight from the source CSV.

Deliberately uses only the standard library and never imports the app pipeline, so a bug
there cannot leak into the expected answers.
"""
import csv
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean, median

DATA_PATH = Path(__file__).resolve().parent.parent / "data" / "raw" / "county_06037-06083.csv"

# Specific to this dataset: 2024 HMDA, Los Angeles + Santa Barbara counties
# (county_06037-06083.csv). Update it if the source file changes.
EXPECTED_ROW_COUNT = 208_881

loan_types = {
    "1": "Conventional",
    "2": "FHA",
    "3": "VA",
    "4": "USDA RHS/FSA",
}

# HMDA action_taken codes 1-8 (originated ... preapproval approved but not accepted).
action_taken_codes = {str(code) for code in range(1, 9)}

reason_names = {
    "1": "Debt-to-income ratio",
    "2": "Employment history",
    "3": "Credit history",
    "4": "Collateral",
    "5": "Insufficient cash",
    "6": "Unverifiable information",
    "7": "Credit application incomplete",
    "8": "Mortgage insurance denied",
    "9": "Other",
}

# Codes that must stand alone in denial_reason-1 (FIG: "leave the remaining fields blank").
NOT_APPLICABLE = "10"
EXEMPT = "1111"


def read_rows(path=DATA_PATH):
    """Yield (line_number, row) for each CSV row, after basic validation shared by all checks.

    Fails on unknown loan_type / action_taken codes and, once the file is exhausted, on a row
    count that differs from this dataset's expected count.
    """
    row_count = 0

    with open(path, newline="", encoding="utf-8") as file:
        # start=2: line 1 is the header
        for line_number, row in enumerate(csv.DictReader(file), start=2):
            if row["loan_type"] not in loan_types:
                raise ValueError(f"line {line_number}: unknown loan_type {row['loan_type']!r}")
            if row["action_taken"] not in action_taken_codes:
                raise ValueError(f"line {line_number}: unknown action_taken {row['action_taken']!r}")

            row_count += 1
            yield line_number, row

    if row_count != EXPECTED_ROW_COUNT:
        raise ValueError(f"read {row_count:,} rows, expected {EXPECTED_ROW_COUNT:,} for this dataset")


# --- Loan amount by loan type -------------------------------------------------------------

AMOUNT_POPULATIONS = [
    ("all", "All rows (action_taken 1-8, incl. purchased loans and preapprovals)"),
    ("originated", "Originated loans (action_taken 1)"),
]


def summarize(amounts):
    """Full-precision statistics; rounding happens only when printing."""
    if not amounts:
        return {"count": 0, "mean": None, "median": None}
    return {"count": len(amounts), "mean": mean(amounts), "median": median(amounts)}


def check_loan_amounts():
    groups = {name: defaultdict(list) for name, _ in AMOUNT_POPULATIONS}
    row_count = 0

    for _, row in read_rows():
        row_count += 1
        amount = float(row["loan_amount"])
        groups["all"][row["loan_type"]].append(amount)
        if row["action_taken"] == "1":
            groups["originated"][row["loan_type"]].append(amount)

    grouped_count = sum(len(amounts) for amounts in groups["all"].values())
    if grouped_count != row_count:
        raise ValueError(f"loan_type groups hold {grouped_count:,} rows, but {row_count:,} were read")

    results = {
        name: {code: summarize(groups[name][code]) for code in loan_types}
        for name, _ in AMOUNT_POPULATIONS
    }

    print(f"Rows read: {row_count:,} (matches the expected count for this dataset)")
    print("Note: loan_amount values are the published $10,000-bin midpoints (e.g. $117,834 is published")
    print("as $115,000), so these statistics are exact for the published data but approximate for the")
    print("underlying loans. Dollars are rounded for display only.")

    for code, label in loan_types.items():
        print(f"\n{label}")

        for name, population in AMOUNT_POPULATIONS:
            stats = results[name][code]

            if not stats["count"]:
                print(f"{population}: no records")
                continue

            print(
                f"{population}: count={stats['count']:,}, "
                f"mean=${stats['mean']:,.0f}, "
                f"median=${stats['median']:,.0f}"
            )

    return results


# --- Denial reasons -----------------------------------------------------------------------

DENIAL_POPULATIONS = [
    ("denied", "Denied applications (action_taken 3)", {"3"}),
    ("denied_incl_preapprovals", "Denied incl. denied preapprovals (action_taken 3 and 7)", {"3", "7"}),
]
DENIED_ACTIONS = {"3", "7"}


def denial_status(line_number, row):
    """Return (status, reasons) for one row, failing on combinations the filing rules forbid.

    status is "reasons", "exempt" (1111), "not_applicable" (10) or "blank" (all slots empty);
    reasons is the list of real reason codes 1-9.
    """
    codes = [row[f"denial_reason-{i}"] for i in range(1, 5)]
    filled = [code for code in codes if code != ""]

    for code in filled:
        if code not in reason_names and code not in (NOT_APPLICABLE, EXEMPT):
            raise ValueError(f"line {line_number}: unknown denial reason {code!r}")
    if len(filled) != len(set(filled)):
        raise ValueError(f"line {line_number}: denial reason repeated within the row: {codes}")
    if (NOT_APPLICABLE in filled or EXEMPT in filled) and len(filled) > 1:
        raise ValueError(f"line {line_number}: code 10 or 1111 combined with other reasons: {codes}")

    reasons = [code for code in filled if code in reason_names]
    if reasons and row["action_taken"] not in DENIED_ACTIONS:
        raise ValueError(
            f"line {line_number}: action_taken {row['action_taken']} is not a denial "
            f"but has denial reasons {reasons}"
        )

    if reasons:
        return "reasons", reasons
    if filled == [EXEMPT]:
        return "exempt", []
    if filled == [NOT_APPLICABLE]:
        return "not_applicable", []
    return "blank", []


def check_denial_reasons():
    totals = Counter()
    statuses = {name: Counter() for name, _, _ in DENIAL_POPULATIONS}
    reason_counts = {name: Counter() for name, _, _ in DENIAL_POPULATIONS}

    for line_number, row in read_rows():
        status, reasons = denial_status(line_number, row)

        for name, _, actions in DENIAL_POPULATIONS:
            if row["action_taken"] in actions:
                totals[name] += 1
                statuses[name][status] += 1
                # Each application counts once per reason (repeats are rejected above).
                reason_counts[name].update(reasons)

    results = {}
    for name, label, _ in DENIAL_POPULATIONS:
        # All nine reasons, including zeros; highest count first, ties broken by code.
        ordered = sorted(reason_names, key=lambda code: (-reason_counts[name][code], int(code)))
        results[name] = {
            "records": totals[name],
            "with_reasons": statuses[name]["reasons"],
            "exempt": statuses[name]["exempt"],
            "not_applicable": statuses[name]["not_applicable"],
            "blank": statuses[name]["blank"],
            "reasons": {code: reason_counts[name][code] for code in ordered},
        }

        r = results[name]
        print(f"\n{label}")
        print(f"Records: {r['records']:,}")
        print(f"  With at least one reason (codes 1-9): {r['with_reasons']:,}")
        print(f"  Exempt, no reasons reported (code 1111): {r['exempt']:,}")
        print(f"  Not applicable (code 10): {r['not_applicable']:,}")
        print(f"  All reason fields blank: {r['blank']:,}")
        print("  Applications citing each reason:")
        for code, count in r["reasons"].items():
            print(f"    {code} {reason_names[code]}: {count:,}")

    print("\nAn application can cite up to four reasons, so reason counts overlap.")

    return results


def main():
    return {"loan_amounts": check_loan_amounts(), "denial_reasons": check_denial_reasons()}


if __name__ == "__main__":
    main()
