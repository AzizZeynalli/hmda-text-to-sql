"""Compute the numerical expected answers (q01-q13) straight from the raw CSV.

Usage:
    .venv/bin/python eval/compute_expected.py           # compare with expected_results.json
    .venv/bin/python eval/compute_expected.py --write   # rewrite q01-q13 in expected_results.json

Like reference_checks.py, whose row validation and denial-reason rules it reuses, this uses only
the standard library and never touches DuckDB or the app pipeline. Entries it does not compute
(the clarification and refusal questions, q14-q18) are left exactly as they are.
"""
import argparse
import json
import math
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

import reference_checks as rc

EXPECTED_PATH = Path(__file__).resolve().parent / "expected_results.json"

LOS_ANGELES = "06037"
SANTA_BARBARA = "06083"
county_names = {LOS_ANGELES: "Los Angeles County", SANTA_BARBARA: "Santa Barbara County"}

# DuckDB means are DOUBLE; the reference means are float sums. Allow a sub-cent difference.
MEAN_TOLERANCE_DOLLARS = 0.005

# Denial-reason questions: question id -> which rows are in the population.
DENIAL_QUESTIONS = {
    "q10": lambda row: row["action_taken"] == "3",
    "q11": lambda row: row["action_taken"] == "3" and row["county_code"] == SANTA_BARBARA,
    "q12": lambda row: row["action_taken"] in ("3", "7"),
}


def plain_number(value):
    """Write whole-dollar floats as ints (all loan amounts are $5,000-ending bin midpoints)."""
    value = float(value)
    return int(value) if value.is_integer() else value


def amount_stats(amounts):
    stats = rc.summarize(amounts)
    return {
        "record_count": stats["count"],
        "mean": plain_number(stats["mean"]),
        "median": plain_number(stats["median"]),
    }


def amount_groups(amounts_by_type):
    return {
        code: {"label": label, **amount_stats(amounts_by_type[code])}
        for code, label in rc.loan_types.items()
        if amounts_by_type[code]
    }


def denial_entry(total, statuses, reason_counts):
    # Same ordering rule as reference_checks: highest count first, ties broken by code.
    order = sorted(rc.reason_names, key=lambda code: (-reason_counts[code], int(code)))
    return {
        "status": "answered",
        "total": total,
        "with_reasons": statuses["reasons"],
        "reporting_statuses": {
            "exempt": statuses["exempt"],
            "not_applicable": statuses["not_applicable"],
            "blank": statuses["blank"],
        },
        "reason_counts": {code: reason_counts[code] for code in rc.reason_names},
        "reason_order": order,
    }


def compute():
    """Return {question_id: expected entry} for q01-q13, in one pass over the CSV."""
    row_count = 0
    by_county = Counter()
    by_action = Counter()
    originated_by_county = Counter()
    originated_amounts = defaultdict(list)
    all_amounts = defaultdict(list)
    santa_barbara_fha_amounts = []
    usda_over_billion = 0
    denial_totals = Counter()
    denial_statuses = {qid: Counter() for qid in DENIAL_QUESTIONS}
    denial_reasons = {qid: Counter() for qid in DENIAL_QUESTIONS}

    for line_number, row in rc.read_rows():
        if row["county_code"] not in county_names:
            raise ValueError(f"line {line_number}: unexpected county_code {row['county_code']!r}")

        row_count += 1
        by_county[row["county_code"]] += 1
        by_action[row["action_taken"]] += 1
        amount = float(row["loan_amount"])
        all_amounts[row["loan_type"]].append(amount)

        if row["action_taken"] == "1":
            originated_by_county[row["county_code"]] += 1
            originated_amounts[row["loan_type"]].append(amount)
            if row["county_code"] == SANTA_BARBARA and row["loan_type"] == "2":
                santa_barbara_fha_amounts.append(amount)
            if row["loan_type"] == "4" and amount > 1_000_000_000:
                usda_over_billion += 1

        status, reasons = rc.denial_status(line_number, row)
        for qid, in_population in DENIAL_QUESTIONS.items():
            if in_population(row):
                denial_totals[qid] += 1
                denial_statuses[qid][status] += 1
                denial_reasons[qid].update(reasons)

    def count(n):
        return {"status": "answered", "record_count": n}

    expected = {
        "q01": count(row_count),
        "q02": count(by_county[LOS_ANGELES]),
        "q03": count(by_county[SANTA_BARBARA]),
        "q04": count(sum(by_action[str(code)] for code in range(1, 6))),
        "q05": {
            "status": "answered",
            "groups": {
                code: {"label": name, "record_count": originated_by_county[code]}
                for code, name in county_names.items()
            },
        },
        "q06": count(by_action["6"]),
        "q07": {
            "status": "answered",
            "mean_tolerance_dollars": MEAN_TOLERANCE_DOLLARS,
            "groups": amount_groups(originated_amounts),
        },
        "q08": {
            "status": "answered",
            "mean_tolerance_dollars": MEAN_TOLERANCE_DOLLARS,
            **amount_stats(santa_barbara_fha_amounts),
        },
        "q09": {
            "status": "answered",
            "mean_tolerance_dollars": MEAN_TOLERANCE_DOLLARS,
            "groups": amount_groups(all_amounts),
        },
        "q13": count(usda_over_billion),
    }
    for qid in DENIAL_QUESTIONS:
        expected[qid] = denial_entry(denial_totals[qid], denial_statuses[qid], denial_reasons[qid])

    return {qid: expected[qid] for qid in sorted(expected)}


def differences(computed, stored, path, tolerance=None):
    """List human-readable differences; means compare within the entry's tolerance."""
    if isinstance(computed, dict) and isinstance(stored, dict):
        tolerance = stored.get("mean_tolerance_dollars", tolerance)
        found = []
        for key in computed.keys() | stored.keys():
            if key not in stored:
                found.append(f"{path}.{key}: missing from expected_results.json (computed {computed[key]!r})")
            elif key not in computed:
                found.append(f"{path}.{key}: in expected_results.json but not computed ({stored[key]!r})")
            else:
                found += differences(computed[key], stored[key], f"{path}.{key}", tolerance)
        return sorted(found)

    if path.endswith(".mean") and tolerance is not None and isinstance(stored, (int, float)):
        same = math.isclose(computed, stored, rel_tol=0, abs_tol=tolerance)
    else:
        # 455000 and 455000.0 are equal; True and 1 are not.
        same = computed == stored and isinstance(computed, bool) == isinstance(stored, bool)
    return [] if same else [f"{path}: expected_results.json has {stored!r}, CSV gives {computed!r}"]


def to_json(data):
    """Two-space JSON with short lists of scalars kept on one line, matching the hand-written file."""
    text = json.dumps(data, indent=2, ensure_ascii=False)
    return re.sub(
        r"\[[^\[\]{}]*\]",
        lambda match: "[" + ", ".join(json.dumps(item) for item in json.loads(match.group(0))) + "]",
        text,
    ) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--write",
        action="store_true",
        help="replace the q01-q13 entries in expected_results.json with the computed values",
    )
    args = parser.parse_args(argv)

    stored = json.loads(EXPECTED_PATH.read_text(encoding="utf-8"))
    computed = compute()

    problems = []
    for qid, entry in computed.items():
        if qid not in stored:
            problems.append(f"{qid}: missing from expected_results.json")
        else:
            problems += differences(entry, stored[qid], qid)

    if args.write:
        # Keep the file's question order; computed entries replace stored ones, others stay as-is.
        updated = {qid: computed.get(qid, entry) for qid, entry in stored.items()}
        updated.update({qid: entry for qid, entry in computed.items() if qid not in stored})
        EXPECTED_PATH.write_text(to_json(updated), encoding="utf-8")
        print(f"Wrote {', '.join(computed)} to {EXPECTED_PATH.name}; other entries left unchanged.")
        for problem in problems:
            print(" - updated", problem)
        return

    if problems:
        print(f"{EXPECTED_PATH.name} differs from the values computed from the CSV:")
        for problem in problems:
            print(" -", problem)
        print("Rerun with --write to replace q01-q13 with the computed values.")
        raise SystemExit(1)

    print(f"{EXPECTED_PATH.name} matches the CSV for {', '.join(computed)}.")


if __name__ == "__main__":
    sys.exit(main())
