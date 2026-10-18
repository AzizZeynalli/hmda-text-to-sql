import csv
from collections import defaultdict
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

POPULATIONS = [
    ("all", "All rows (action_taken 1-8, incl. purchased loans and preapprovals)"),
    ("originated", "Originated loans (action_taken 1)"),
]


def load_amounts(path):
    """Return ({population: {loan_type: [amounts]}}, row_count), failing on unknown codes."""
    groups = {name: defaultdict(list) for name, _ in POPULATIONS}
    row_count = 0

    with open(path, newline="", encoding="utf-8") as file:
        # start=2: line 1 is the header
        for line_number, row in enumerate(csv.DictReader(file), start=2):
            row_count += 1
            loan_type = row["loan_type"]
            action_taken = row["action_taken"]

            if loan_type not in loan_types:
                raise ValueError(f"line {line_number}: unknown loan_type {loan_type!r}")
            if action_taken not in action_taken_codes:
                raise ValueError(f"line {line_number}: unknown action_taken {action_taken!r}")

            amount = float(row["loan_amount"])
            groups["all"][loan_type].append(amount)
            if action_taken == "1":
                groups["originated"][loan_type].append(amount)

    return groups, row_count


def summarize(amounts):
    """Full-precision statistics; rounding happens only when printing."""
    if not amounts:
        return {"count": 0, "mean": None, "median": None}
    return {"count": len(amounts), "mean": mean(amounts), "median": median(amounts)}


def main():
    groups, row_count = load_amounts(DATA_PATH)

    if row_count != EXPECTED_ROW_COUNT:
        raise ValueError(f"read {row_count:,} rows, expected {EXPECTED_ROW_COUNT:,} for this dataset")

    grouped_count = sum(len(amounts) for amounts in groups["all"].values())
    if grouped_count != row_count:
        raise ValueError(f"loan_type groups hold {grouped_count:,} rows, but {row_count:,} were read")

    results = {
        name: {code: summarize(groups[name][code]) for code in loan_types}
        for name, _ in POPULATIONS
    }

    print(f"Rows read: {row_count:,} (matches the expected count for this dataset)")
    print("Note: loan_amount values are the published $10,000-bin midpoints (e.g. $117,834 is published")
    print("as $115,000), so these statistics are exact for the published data but approximate for the")
    print("underlying loans. Dollars are rounded for display only.")

    for code, label in loan_types.items():
        print(f"\n{label}")

        for name, population in POPULATIONS:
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


if __name__ == "__main__":
    main()
