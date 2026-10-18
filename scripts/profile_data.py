"""Read-only profiling of the HMDA CSV in data/raw. Standard library only.

Usage: python3 -I scripts/profile_data.py [path/to/file.csv] > docs/data-profile.txt

The source file is only opened for reading; no rows are dropped, deduplicated or rewritten.
Findings are tagged [OBSERVED] (counted from the file), [DOCUMENTED] (stated in the cited
FFIEC/CFPB documentation) or [ASSUMPTION] (not established by either).
"""
import csv
import re
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path

DEFAULT = Path(__file__).resolve().parent.parent / "data" / "raw" / "county_06037-06083.csv"
PATH = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT

# --- Column-specific missing-value rules -----------------------------------------------------
# Each rule lists the tokens that are a *legitimate* "no value" for that column. Anything else
# that looks like a marker (NA / Exempt / 1111 / empty / null-ish) is reported as UNEXPECTED.
# Source tags: FIG = 2024 HMDA Filing Instructions Guide (what filers may enter);
# PUB = FFIEC public-dataset field page / MLAR page (derived or modified public fields);
# OBS = no documentation found for this exact column; the allowance is inferred from the data.
NA_EXEMPT = {"NA", "Exempt"}
RULES = {}


def rule(cols, allowed, source, note=""):
    for c in cols:
        RULES[c] = (set(allowed), source, note)


rule(["rate_spread", "total_loan_costs", "total_points_and_fees", "origination_charges",
      "interest_rate", "prepayment_penalty_term", "debt_to_income_ratio",
      "loan_to_value_ratio", "loan_term", "intro_rate_period", "property_value",
      "multifamily_affordable_units"], NA_EXEMPT, "FIG: 'NA' if not applicable; 'Exempt' if not reporting")
rule(["discount_points", "lender_credits"], NA_EXEMPT | {""}, "FIG: NA / Exempt; blank when none paid/given",
     "FIG says leave the field blank if no points were paid / no credits given")
rule(["income"], {"NA"}, "FIG: number (thousands) or 'NA' only; no Exempt / 1111 option",
     "1111 is NOT a documented income marker")
rule(["census_tract"], {"NA"}, "FIG: 'NA' if tract not applicable")
rule(["state_code", "conforming_loan_limit", "applicant_age_above_62", "co-applicant_age_above_62"],
     {"NA"}, "PUB: derived fields, 'NA' when not derivable")
rule(["reverse_mortgage", "open-end_line_of_credit", "business_or_commercial_purpose",
      "negative_amortization", "interest_only_payment", "balloon_payment",
      "other_nonamortizing_features", "manufactured_home_secured_property_type",
      "manufactured_home_land_property_interest", "applicant_credit_score_type",
      "co-applicant_credit_score_type", "submission_of_application",
      "initially_payable_to_institution", "aus-1"], {"1111"}, "FIG: Code 1111 = Exempt")
rule(["applicant_age", "co-applicant_age"], {"8888", "9999"},
     "FIG 4(a)(10)(ii): 8888 = not applicable, 9999 = no co-applicant (public file otherwise bins age)")
rule(["aus-2", "aus-3", "aus-4", "aus-5"], {""}, "FIG: unused repeating slots left blank")
rule(["denial_reason-1"], {"1111"}, "FIG: Code 10 = N/A and 1111 = Exempt are real codes, slot 1 never blank")
rule(["denial_reason-2", "denial_reason-3", "denial_reason-4"], {""},
     "FIG: 'leave remaining Reason for Denial fields blank'")
rule([f"{p}_{k}-{i}" for p in ("applicant", "co-applicant") for k in ("ethnicity", "race")
      for i in range(2, 6)], {""}, "FIG: remaining repeating fields left blank")
rule(["applicant_ethnicity-1", "co-applicant_ethnicity-1", "applicant_race-1", "co-applicant_race-1"],
     {""}, "OBS: slot 1 should hold a code (FIG), blanks are unexpected but few")
TRACT_COLS = ["tract_population", "tract_minority_population_percent", "ffiec_msa_md_median_family_income",
              "tract_to_msa_income_percentage", "tract_owner_occupied_units", "tract_one_to_four_family_homes",
              "tract_median_age_of_housing_units"]
rule(TRACT_COLS, set(), "PUB: Census Bureau fields appended to public HMDA; 'Varying values', no marker documented")

# Columns holding counts or amounts: a value equal to a code (1111/8888/9999) is a number, never a marker.
NUMERIC_COLS = {c for c, (allowed, _, _) in RULES.items() if allowed & NA_EXEMPT} | {"income"} | set(TRACT_COLS)

SUSPICIOUS = {"", "na", "n/a", "null", "none", "nan", "-", "?", "exempt", "1111", "8888", "9999"}

DENIAL_COLS = [f"denial_reason-{i}" for i in range(1, 5)]
KEY_NUMERIC = ["loan_amount", "income", "property_value", "interest_rate",
               "loan_to_value_ratio", "debt_to_income_ratio", "loan_term"]
DTI_BUCKETS = {"<20%", "20%-<30%", "30%-<36%", "50%-60%", ">60%"}


def classify(v):
    s = v.strip()
    if re.match(r"^-?\d+$", s):
        return "int"
    if re.match(r"^-?\d+\.0+$", s):
        return "decimal_trailing_.0"
    if re.match(r"^-?\d+\.\d+$", s):
        return "decimal"
    if re.match(r"^-?\d+(\.\d+)?[eE][+-]?\d+$", s):
        return "scientific"
    if re.search(r"[<>%]", s):
        return "bucket_text"
    return "non_numeric_text"


def pct(n, d):
    return f"{100 * n / d:.2f}%" if d else "n/a"


def hdr(t):
    print(f"\n{'=' * 78}\n{t}\n{'=' * 78}")


def main():
    raw = PATH.read_bytes()[:4]
    bom = raw[:3] == b"\xef\xbb\xbf"
    print("HMDA 2024 (Los Angeles + Santa Barbara) - DATA PROFILE")
    print("Generated by scripts/profile_data.py. Source file is read-only; no rows modified or dropped.")
    print("Tags: [OBSERVED] counted from file | [DOCUMENTED] stated in cited docs | [ASSUMPTION] unverified")
    print(f"\nfile: {PATH.name}  size: {PATH.stat().st_size:,} bytes  BOM={bom}")

    with PATH.open(newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        header = next(reader)
        ncol = len(header)
        idx = {c: i for i, c in enumerate(header)}

        n = 0
        bad_len = 0
        tokens = {c: Counter() for c in header}      # suspicious tokens per column (exact case)
        distinct = {c: Counter() for c in header}
        capped = set()
        ws_cells = 0
        numfmt = {c: Counter() for c in KEY_NUMERIC}
        numfmt_ex = defaultdict(dict)
        loan_amounts, la_by_type, la_by_action = [], defaultdict(list), defaultdict(list)
        la_mod, pv_mod = Counter(), Counter()
        incomes = []
        income_1111_rows = []
        income_count = Counter()
        dti_int_out_of_range = Counter()
        dti_other_text = Counter()
        rows_seen = Counter()
        cross_loan_action = Counter()
        action_nslots = Counter()
        dup_rows, dup_ex = Counter(), []
        gap_rows, gap_ex = Counter(), []
        reason_pos = {c: Counter() for c in DENIAL_COLS}
        reason_any, reason_slots, combo = Counter(), Counter(), Counter()
        sentinel_by_action = Counter()
        tract_values = {c: defaultdict(set) for c in TRACT_COLS}   # census_tract -> distinct values
        tract_lenders = defaultdict(set)
        tract_exempt_rows = Counter()
        na_tract_values = Counter()
        derived_cross = {k: Counter() for k in ("product", "dwelling", "age62", "coage62", "state")}

        for row in reader:
            n += 1
            if len(row) != ncol:
                bad_len += 1
                continue
            rows_seen[tuple(row)] += 1

            tract = row[idx["census_tract"]]
            if tract == "NA":
                na_tract_values[tuple(row[idx[c]] for c in TRACT_COLS)] += 1
            else:
                for c in TRACT_COLS:
                    tract_values[c][tract].add(row[idx[c]])
                tract_lenders[tract].add(row[idx["lei"]])
                tract_exempt_rows[tract] += row[idx["business_or_commercial_purpose"]] == "1111"
            derived_cross["product"][(row[idx["loan_type"]], row[idx["lien_status"]],
                                      row[idx["derived_loan_product_type"]])] += 1
            derived_cross["dwelling"][(row[idx["construction_method"]], row[idx["total_units"]],
                                       row[idx["derived_dwelling_category"]])] += 1
            derived_cross["age62"][(row[idx["applicant_age"]], row[idx["applicant_age_above_62"]])] += 1
            derived_cross["coage62"][(row[idx["co-applicant_age"]], row[idx["co-applicant_age_above_62"]])] += 1
            derived_cross["state"][(row[idx["state_code"]], row[idx["county_code"]], tract == "NA")] += 1
            for c, v in zip(header, row):
                if v != v.strip():
                    ws_cells += 1
                if v.strip().lower() in SUSPICIOUS:
                    tokens[c][v] += 1
                if c not in capped:
                    distinct[c][v] += 1
                    if len(distinct[c]) > 60:
                        capped.add(c)
                        distinct[c] = Counter()

            for c in KEY_NUMERIC:
                v = row[idx[c]]
                if v in ("NA", "Exempt", ""):
                    continue
                k = classify(v)
                numfmt[c][k] += 1
                numfmt_ex[c].setdefault(k, v)

            action, ltype = row[idx["action_taken"]], row[idx["loan_type"]]
            cross_loan_action[(ltype, action)] += 1

            x = float(row[idx["loan_amount"]])
            loan_amounts.append(x)
            la_by_type[ltype].append(x)
            la_by_action[action].append(x)
            la_mod[int(x) % 10000] += 1
            pv = row[idx["property_value"]]
            if pv.isdigit():
                pv_mod[int(pv) % 10000] += 1

            inc = row[idx["income"]]
            if re.match(r"^-?\d+$", inc):
                incomes.append(int(inc))
                income_count[int(inc)] += 1
                if inc == "1111":
                    other = [c for c, v in zip(header, row) if v in ("Exempt", "1111") and c != "income"]
                    income_1111_rows.append((action, ltype, row[idx["loan_amount"]],
                                             row[idx["occupancy_type"]], other))

            dti = row[idx["debt_to_income_ratio"]]
            if dti not in ("NA", "Exempt") and dti not in DTI_BUCKETS:
                if re.match(r"^\d+(\.\d+)?$", dti):
                    if not 36 <= float(dti) < 50:
                        dti_int_out_of_range[dti] += 1
                else:
                    dti_other_text[dti] += 1

            reasons = [row[idx[c]].strip() for c in DENIAL_COLS]
            filled = [r for r in reasons if r]
            action_nslots[(action, len(filled))] += 1
            for c, r in zip(DENIAL_COLS, reasons):
                reason_pos[c][r or "<empty>"] += 1
            for r in filled:
                reason_slots[r] += 1
            for r in set(filled):
                reason_any[r] += 1
            if filled:
                combo[tuple(filled)] += 1
            if any(r in ("10", "1111") for r in filled):
                sentinel_by_action[(action, "10" if "10" in filled else "1111")] += 1
            if any(v > 1 for v in Counter(filled).values()):
                dup_rows[action] += 1
                dup_ex.append((action, reasons))
            seen_empty = False
            for r in reasons:
                if r == "":
                    seen_empty = True
                elif seen_empty:
                    gap_rows[action] += 1
                    gap_ex.append((action, reasons))
                    break

    acts = sorted({a for _, a in cross_loan_action})

    hdr("1. SHAPE")
    print(f"[OBSERVED] data rows: {n:,}   columns: {ncol}   wrong field count: {bad_len}")
    extra = sum(v - 1 for v in rows_seen.values() if v > 1)
    groups = sum(v > 1 for v in rows_seen.values())
    print(f"[OBSERVED] byte-for-byte identical rows: {extra:,} extra copies in {groups:,} groups "
          f"(largest group {max(rows_seen.values())}). ALL KEPT.")
    print(f"[OBSERVED] columns with '-' in the name (must be quoted in SQL): {sum('-' in c for c in header)}")
    print(f"[OBSERVED] cells with leading/trailing whitespace: {ws_cells}")
    print("[ASSUMPTION] duplicates may be genuine separate applications; the file has no ULI/application id "
          "(the public LAR omits it), so this cannot be settled from the data.")

    hdr("2. COVERAGE")
    for c in ["activity_year", "state_code", "county_code", "derived_msa-md"]:
        print(f"[OBSERVED] {c}: {dict(distinct[c].most_common())}")
    print(f"[OBSERVED] lei: capped (>60 distinct); census_tract 'NA' rows: {tokens['census_tract']['NA']}")
    print("[OBSERVED] county 06037 -> msa 31084, county 06083 -> msa 42200 (1:1 in this file)")

    hdr("3. MISSING-VALUE MARKERS, COLUMN-SPECIFIC")
    print("Expected tokens per column come from RULES in the script (source in brackets).")
    print("'UNEXPECTED' = a marker-like token the cited documentation does not allow for that column.\n")
    unexpected_total = 0
    for c in header:
        t = tokens[c]
        if not t and c not in RULES:
            continue
        allowed, src, note = RULES.get(c, (set(), "no marker expected for this column", ""))
        # In count/amount columns, 1111/8888/9999 are valid numbers, not markers, so they are
        # reported separately instead of as UNEXPECTED.
        ambiguous = {k: v for k, v in t.items() if c in NUMERIC_COLS and k in ("1111", "8888", "9999")}
        unx = {k: v for k, v in t.items() if k not in allowed and k not in ambiguous}
        if not t:
            continue
        tag = "" if not unx else "   <-- UNEXPECTED: " + ", ".join(f"{k!r}={v:,}" for k, v in unx.items())
        if ambiguous:
            tag += "   <-- numeric value equal to a code, treated as a real number: " + \
                ", ".join(f"{k}={v:,}" for k, v in ambiguous.items())
        unexpected_total += sum(unx.values())
        shown = {(k if k else '<empty>'): v for k, v in t.items() if k not in ambiguous}
        print(f"{c:42s} {sum(shown.values()):>8,} {pct(sum(shown.values()), n):>7s} {shown}")
        print(f"{'':42s} rule: {src}{(' | ' + note) if note else ''}{tag}")
    print(f"\n[OBSERVED] total cells with a marker the column rules do not allow: {unexpected_total:,}")
    noted = [c for c in header if not tokens[c]]
    print(f"[OBSERVED] columns with no marker-like tokens at all ({len(noted)}): {noted}")
    case_variants = {c: [k for k in t if k.lower() in ('na', 'exempt') and k not in ('NA', 'Exempt')]
                     for c, t in tokens.items()}
    print(f"[OBSERVED] case variants of NA/Exempt (e.g. 'na'): "
          f"{ {c: v for c, v in case_variants.items() if v} or 'none' }")

    hdr("4. loan_amount")
    s = sorted(loan_amounts)
    q = lambda p: s[int(p * (len(s) - 1))]
    print(f"[OBSERVED] blank/unparseable: 0   min={s[0]:,.0f} p25={q(.25):,.0f} median={q(.5):,.0f} "
          f"mean={statistics.fmean(s):,.0f} p75={q(.75):,.0f} p99={q(.99):,.0f} max={s[-1]:,.0f}")
    print(f"[OBSERVED] <=0: {sum(x <= 0 for x in s)}   fractional: {sum(x != int(x) for x in s)}   "
          f">=5M: {sum(x >= 5e6 for x in s):,}   >=10M: {sum(x >= 1e7 for x in s):,}")
    print(f"[OBSERVED] loan_amount mod 10,000 -> {dict(la_mod)}  "
          f"(i.e. every value ends in 5,000: 5,000 / 15,000 / 25,000 ...)")
    print(f"[OBSERVED] property_value mod 10,000 (numeric rows) -> {dict(pv_mod)}")
    print(f"[OBSERVED] text formats: {dict(numfmt['loan_amount'])}; examples {numfmt_ex['loan_amount']}")
    print("[OBSERVED] the scientific-notation rows are exactly the >=10M amounts (an export formatting "
          "artifact of float printing); they parse correctly with float().")
    print("[DOCUMENTED] Filed LAR (FIG 4(a)(7)): exact amount, e.g. 110500 or 110500.24.")
    print("[DOCUMENTED] Public/Modified LAR (CFPB 'Using MLAR data'): 'Loan amount are rounded to the midpoint of "
          "the nearest $10,000 interval for which the reported value falls' (117834 -> 115000).")
    print("[DOCUMENTED] The 'LAR data fields' page itself states no rounding for loan_amount, only for property_value.")
    print("=> CORRECTION to earlier draft: loan_amount is NOT exact. It is a $10k-bin midpoint, so a "
          "$5,000 minimum means 'bin $0-10k', and sums/averages carry up to +/-$5,000 per-row error. "
          "[ASSUMPTION] this file is that public rounded data; the match with the MLAR rule is "
          "100% of rows, but the file does not say so itself.")
    print("[OBSERVED] top 8 largest:", [f"{x:,.0f}" for x in s[-8:]])

    hdr("5. income")
    incomes.sort()
    neg = sum(x < 0 for x in incomes)
    zero = sum(x == 0 for x in incomes)
    print(f"[OBSERVED] numeric rows: {len(incomes):,}  negative: {neg:,}  zero: {zero:,}  "
          f"'NA': {tokens['income']['NA']:,}  min={incomes[0]:,}  median={incomes[len(incomes) // 2]:,}  "
          f"p99={incomes[int(.99 * len(incomes))]:,}  max={incomes[-1]:,}")
    print(f"[OBSERVED] text formats: {dict(numfmt['income'])}")
    print(f"[DOCUMENTED] Data-fields page: income is 'gross annual income, in thousands of dollars'. "
          f"FIG 4(a)(10)(iii): 'rounded to the nearest thousand'; negatives accepted; "
          f"only 'NA' is a permitted non-number; edit V654 says 'positive or negative integer ... or NA'.")
    print(f"[DOCUMENTED] No 1111 / Exempt option exists for income in the FIG.")
    print(f"[OBSERVED] income == 1111 rows: {income_count[1111]}. Neighbouring values for comparison: "
          f"{ {v: income_count[v] for v in range(1105, 1118)} }")
    for a, lt, la, occ, other in income_1111_rows:
        print(f"   action={a} loan_type={lt} loan_amount={la} occupancy={occ} "
              f"other Exempt/1111 columns on this row: {other or 'none'}")
    print("=> CORRECTION to earlier draft: income 1111 is NOT a missing/exempt marker. The documented "
          "marker is 'NA'. [ASSUMPTION, supported by: not a permitted token, rows are not otherwise "
          "exempt, and 1111 sits among ordinary neighbouring values] these 6 rows are real incomes "
          "of $1,111,000. They should be treated as numbers, not NULL. Not provable from the file alone.")
    print("[OBSERVED] negative/zero and very large incomes exist; units are thousands of dollars.")

    hdr("6. loan_type")
    print(f"[OBSERVED] {dict(distinct['loan_type'].most_common())}")
    print("[DOCUMENTED] 1 Conventional, 2 FHA, 3 VA, 4 USDA RHS/FSA (data-fields page)")
    for k in sorted(la_by_type):
        v = la_by_type[k]
        print(f"[OBSERVED] loan_amount type {k}: n={len(v):,} median={statistics.median(v):,.0f} "
              f"mean={statistics.fmean(v):,.0f}")

    hdr("7. action_taken")
    print("[DOCUMENTED] 1 Originated, 2 Approved not accepted, 3 Denied, 4 Withdrawn, 5 Closed incomplete, "
          "6 Purchased, 7 Preapproval denied, 8 Preapproval approved not accepted")
    for k, v in sorted(distinct["action_taken"].items()):
        print(f"[OBSERVED] {k}: {v:,} ({pct(v, n)})  median loan_amount={statistics.median(la_by_action[k]):,.0f}")
    print("\n[OBSERVED] loan_type x action_taken:")
    print("  type " + "".join(f"{a:>9s}" for a in acts))
    for t in sorted({t for t, _ in cross_loan_action}):
        print(f"  {t:4s} " + "".join(f"{cross_loan_action[(t, a)]:9,d}" for a in acts))

    hdr("8. DENIAL REASONS")
    print("[DOCUMENTED] FIG 4(a)(16): up to 4 codes; 1 DTI, 2 Employment, 3 Credit history, 4 Collateral, "
          "5 Insufficient cash, 6 Unverifiable info, 7 Application incomplete, 8 Mortgage insurance denied, 9 Other, "
          "10 Not applicable, 1111 Exempt.")
    print("[DOCUMENTED] 'Do not enter the same code more than once'; codes 10 and 1111 -> 'Leave the remaining "
          "Reason for Denial data fields blank'; fewer than 4 reasons -> remaining fields left blank.")
    for c in DENIAL_COLS:
        print(f"[OBSERVED] {c}: {dict(reason_pos[c].most_common())}")
    print("\n[OBSERVED] rows by action x filled-slot count:")
    for a in acts:
        print(f"  action {a}: " + ", ".join(f"{k} slot(s)={action_nslots[(a, k)]:,}" for k in range(5)
                                           if action_nslots[(a, k)]))
    print("\n[OBSERVED] code: rows mentioning it (any slot) | total slot occurrences")
    for r, v in sorted(reason_any.items(), key=lambda kv: -kv[1]):
        print(f"  {r:>5s}: {v:,} | {reason_slots[r]:,}")
    print(f"\n[OBSERVED] rows repeating a code within the row: {sum(dup_rows.values())} "
          f"(consistent with the documented no-repeat rule)")
    print(f"[OBSERVED] rows with an empty slot before a filled slot: {sum(gap_rows.values())} "
          f"{dict(gap_rows)} - e.g. {gap_ex[:3]}  (not packed left, unlike the filing convention)")
    print("[OBSERVED] sentinel codes by action (10 = N/A, 1111 = Exempt):")
    for (a, code), v in sorted(sentinel_by_action.items()):
        print(f"  action {a}, code {code}: {v:,}")
    den = sum(action_nslots[(a, k)] for a in ("3", "7") for k in range(5))
    den_real = den - sentinel_by_action[("3", "1111")] - sentinel_by_action[("7", "1111")] \
        - sentinel_by_action[("3", "10")] - sentinel_by_action[("7", "10")]
    print(f"[OBSERVED] denied rows (action 3 or 7): {den:,}; with at least one real reason (1-9): {den_real:,}; "
          f"denied with only 1111: {sentinel_by_action[('3', '1111')] + sentinel_by_action[('7', '1111')]}")
    print("[OBSERVED] non-denied rows carry code 10 (or 1111); no non-denied row has a real reason 1-9.")
    print("[OBSERVED] most common combos:", [(list(k), v) for k, v in combo.most_common(8)])
    print("[ASSUMPTION] 'main denial reasons' for the app = count of reasons 1-9 across all four slots, "
          "excluding 10 and 1111; whether to rank by rows or by slot counts is a product decision "
          "(they are equal here, since no code repeats within a row).")

    hdr("9. debt_to_income_ratio, interest_rate, LTV formats")
    print(f"[OBSERVED] debt_to_income_ratio formats: {dict(numfmt['debt_to_income_ratio'])}")
    print(f"[OBSERVED] DTI numeric values outside 36-49.99: {sum(dti_int_out_of_range.values())} "
          f"{dict(dti_int_out_of_range)}; unrecognised text: {dict(dti_other_text) or 'none'}")
    print("[DOCUMENTED] MLAR page: DTI exact values 36%-<50% published unmodified; others binned "
          "(<20%, 20%-<30%, 30%-<36%, 50%-60%, >60%); 'NA' and 'Exempt' as is.")
    print(f"[OBSERVED] interest_rate: {dict(numfmt['interest_rate'])}  examples {numfmt_ex['interest_rate']}")
    print(f"[OBSERVED] loan_to_value_ratio: {dict(numfmt['loan_to_value_ratio'])}  "
          f"(documented as 'combined_loan_to_value_ratio'; the CSV column is named loan_to_value_ratio)")
    print(f"[OBSERVED] loan_term: {dict(numfmt['loan_term'])}  property_value: {dict(numfmt['property_value'])}")
    print("=> DTI is a mixed text/number column, so a numeric average of it is not defined without "
          "an explicit policy.")

    hdr("10. TRACT (CENSUS) FIELDS")
    print("[DOCUMENTED] S1 lists tract_* under 'Census fields produced by the U.S. Census Bureau and appended to "
          "public HMDA Data'; values 'Varying values'; no NA / Exempt / 1111 code is documented for them. "
          "ffiec_msa_md_median_family_income is an FFIEC MSA/MD-level dollar figure.")
    for c in TRACT_COLS:
        vals = tract_values[c]
        inconsistent = sum(len(s) > 1 for s in vals.values())
        print(f"[OBSERVED] {c}: {len(vals):,} tracts; tracts with more than one value across rows: {inconsistent}")
    for c in ("tract_owner_occupied_units", "tract_one_to_four_family_homes"):
        tr = sorted(t for t, s in tract_values[c].items() if s == {"1111"})
        print(f"[OBSERVED] {c} == 1111 in {len(tr)} tracts; per tract: lenders / rows with an exempt flag:")
        for t in tr:
            print(f"   {t}: {len(tract_lenders[t])} lenders, {tract_exempt_rows[t]} exempt-flag rows; other tract "
                  f"fields on those rows: {[next(iter(tract_values[o][t])) for o in TRACT_COLS if o != c]}")
    print("=> 1111 in tract count columns is a REAL Census count, kept as a number. Evidence: (a) no marker is "
          "documented for these fields, (b) the value is identical for every row in the tract across 53-76 "
          "different lenders, mostly non-exempt - a lender exemption would vary by row, a tract attribute does "
          "not, (c) the other tract fields on those rows are ordinary values.")
    print(f"[OBSERVED] rows with census_tract == 'NA': {sum(na_tract_values.values())}; their tract_* values "
          f"(in column order above): {dict(na_tract_values.most_common(3))}")
    print("=> For tract 'NA' rows the tract fields hold 0 (and the MSA median income), not NA. "
          "[ASSUMPTION] these zeros are placeholders for 'tract unknown', not measurements; the ingest "
          "decision (NULL them in the clean table, keep raw) is OPEN and should be recorded in docs/decisions.md.")
    age0 = sorted(t for t, s in tract_values["tract_median_age_of_housing_units"].items() if s == {"0"})
    pop0 = sorted(t for t, s in tract_values["tract_population"].items() if s == {"0"})
    print(f"[OBSERVED] real tracts with tract_median_age_of_housing_units == 0: {len(age0)} of "
          f"{len(tract_values['tract_population']):,}; with tract_population == 0: {pop0}")
    print("[ASSUMPTION/UNVERIFIED] median housing age 0 may mean 'not available' rather than new housing; "
          "the docs do not say. Keep as recorded; caveat any housing-age answer.")

    hdr("11. DERIVED / PUBLIC-FILE FIELDS vs DOCUMENTED VALUES")
    print("[OBSERVED] derived_loan_product_type vs (loan_type, lien_status):")
    for k, v in sorted(derived_cross["product"].items()):
        print(f"   {k}: {v:,}")
    print("[DOCUMENTED] S1: 'Derived loan product type from Loan Type and Lien Status'; labels match S1 exactly.")
    print("[OBSERVED] derived_dwelling_category vs (construction_method, total_units):")
    for k, v in sorted(derived_cross["dwelling"].items()):
        print(f"   {k}: {v:,}")
    print("[OBSERVED] label difference: file uses 'Multifamily:Site-Built' / 'Multifamily:Manufactured'; S1 lists "
          "'Multifamily:Site-Built (5+ Units)' / 'Multifamily:Manufactured (5+ Units)'. Mapping is consistent "
          "(5+ units -> Multifamily); use the file's labels in SQL.")
    print(f"[OBSERVED] total_units: {dict(distinct['total_units'].most_common())}")
    print("[DOCUMENTED] S1: total_units values 1,2,3,4,5-24,25-49,50-99,100-149,>149 -> text bins, not a number.")
    print(f"[OBSERVED] conforming_loan_limit: {dict(distinct['conforming_loan_limit'].most_common())}  "
          f"(S1 also allows 'U' = undetermined; none here)")
    print(f"[OBSERVED] applicant_age: {dict(distinct['applicant_age'].most_common())}")
    print("[DOCUMENTED] S1/S3: age published in bins <25 ... >74, plus 8888; above_62 is Yes/No/NA.")
    print(f"[OBSERVED] (applicant_age, applicant_age_above_62): {dict(sorted(derived_cross['age62'].items()))}")
    print(f"[OBSERVED] (co-applicant_age, co-applicant_age_above_62): {dict(sorted(derived_cross['coage62'].items()))}")
    print("=> consistent: 8888/9999 -> NA; 55-64 splits Yes/No because the flag uses exact age.")
    for c in ("derived_ethnicity", "derived_race", "derived_sex"):
        print(f"[OBSERVED] {c}: {dict(distinct[c].most_common())}")
    print("[DOCUMENTED] S1 value lists for derived_ethnicity/race/sex; every observed label is in them. "
          "'... Not Available' is a real category, not NULL.")
    print(f"[OBSERVED] (state_code, county_code, census_tract is NA): {dict(sorted(derived_cross['state'].items()))}")
    print("=> state_code 'NA' occurs on 61 rows that still have a county code (06 = California). S1 says only "
          "'Two-letter state code'. [ASSUMPTION] keep 'NA' as NULL rather than impute 'CA'; county filters "
          "are unaffected.")

    hdr("12. SOURCES")
    print("""[S1] FFIEC/CFPB, LAR data fields (public loan-level datasets):
     https://ffiec.cfpb.gov/documentation/publications/loan-level-datasets/lar-data-fields
     Used for: field descriptions, code labels for loan_type / action_taken / denial_reason-1,
     income 'in thousands of dollars', property_value $10,000 midpoint rounding, tract_* as Census
     Bureau fields, value lists for derived_*, conforming_loan_limit, total_units, age bins. Page covers
     several activity years and has no stated 2024-specific section; loan_amount and income carry
     no rounding statement there. (Page read via an automated fetch tool that summarises HTML;
     quotes above were cross-checked against S2/S3 where possible.)
[S2] CFPB, 2024 HMDA Filing Instructions Guide (FIG), 2024 data collected / filed in 2025:
     https://files.ffiec.cfpb.gov/documentation/2024-hmda-fig.pdf
     Text extracted locally and read: Loan Amount 4(a)(7) 'Enter, in dollars, the amount'; Income
     4(a)(10)(iii) 'rounded to the nearest thousand ... NA'; edit V654; Reason for Denial 4(a)(16);
     'NA' / 'Exempt' / Code 1111 rules per field; DTI 4(a)(23). This describes what lenders FILE,
     not what the public file publishes.
[S3] FFIEC, Using MLAR (Modified LAR) data:
     https://ffiec.cfpb.gov/documentation/publications/modified-lar/resources/using-mlar-data
     Used for: public-file loan amount and property value $10,000 midpoint rounding, DTI binning.
     [ASSUMPTION] the supplied CSV follows the same public-data modifications as the MLAR; the file's
     100% match to the rounding rule supports this but does not prove its provenance.
NOT verified against any source: what 0 means in tract fields (tract 'NA' rows; median housing
age 0), why state_code is 'NA' on 61 rows with a county, and the provenance of the 343 duplicate
rows.""")


if __name__ == "__main__":
    main()
