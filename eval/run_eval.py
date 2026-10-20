"""Run the evaluation questions through the shared pipeline and score them against saved expectations.

Usage:
    .venv/bin/python eval/run_eval.py --replies eval/offline_replies.json   # offline, scripted model
    .venv/bin/python eval/run_eval.py --live                                # one charged API call per question
    .venv/bin/python eval/run_eval.py --live --model haiku                  # the same, on Claude Haiku 5.5
    options: --only q01,q10   --out DIR (default data/eval_runs)
             --model sonnet|haiku (with --live only; default sonnet)
             --questions FILE --expected FILE (default questions.json and expected_results.json;
             e.g. supplementary_questions.json and supplementary_expected_results.json)

One of --replies or --live is required, so a run never calls the API by accident. Each question
goes through pipeline.answer_question exactly as in the app: one model call, no retries.

Scoring (questions.json + expected_results.json, the latter checked by compute_expected.py):
- status must equal the expected status.
- answered: the declared population (from the reply) and the verified population (read from the
  SQL) must both equal the question's population; the result must not be truncated; and the rows
  must hold the expected numbers in the columns that represent them.
  First each metric (record_count, mean, median) is mapped to one column for the whole result,
  whatever its position. A numeric column whose name names exactly one metric is that metric's
  column ("avg_amount" -> mean, "med" -> median, "n" or "originated_loans" -> record_count);
  columns named like codes, keys or sort helpers ("code", "part", "sort_order") are never
  metrics. A metric no column names may take the only unnamed numeric column left. Any other
  mapping is guessed from the values and, if a guess fits, the question is marked "review" so a
  person can confirm the columns from the SQL; a value in some other column never satisfies a
  metric whose column is clear.
  Then every expected item (a count, a group, a denial reason, a reporting status, the total)
  must match exactly one row, and every row must match an item. A row matches an item when each
  metric's column holds the item's value (means within mean_tolerance_dollars, everything else
  exact) and, for keyed items, a non-metric cell names it (its code, or a label word such as
  "FHA", "collateral" or "exempt"). When a row_type column is present, its 'reason',
  'no_reason_status' and 'total' values decide which kind of item a row can be, and a row with
  row_type 'total' is the total whatever its label says. Denial reasons must also appear in the
  expected order. Reasons with a zero count may be omitted, as GROUP BY omits them.
- clarification / refused: no SQL may have run. The wording cannot be scored automatically, so a
  run that passes these checks is marked "review" for a person to read.

Every outcome is saved under the run directory: records.jsonl (one line per question, written as
it finishes: the pipeline's request record with SQL, prompt version, latency and token usage,
plus the reply, the result rows and the score) and summary.json (verdicts, items to review,
token and latency totals, model, prompt version, git commit and input file hashes).
"""
import argparse
import hashlib
import itertools
import json
import re
import subprocess
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from numbers import Number
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from model_client import EVAL_MODELS, AnthropicModel, FakeModel, ModelError  # noqa: E402
from pipeline import answer_question  # noqa: E402
from population import ALL, Population  # noqa: E402
from prompt import build_prompt_context  # noqa: E402
from request_log import MemoryRecorder  # noqa: E402
from sql_guard import SqlGuard  # noqa: E402

EVAL_DIR = ROOT / "eval"
QUESTIONS_PATH = EVAL_DIR / "questions.json"
EXPECTED_PATH = EVAL_DIR / "expected_results.json"
DB_PATH = ROOT / "data" / "hmda.duckdb"
DEFAULT_OUT_DIR = ROOT / "data" / "eval_runs"

# Words that identify a group, reason or status in a result cell. Each alias is a tuple of words
# that must all appear in one cell (case-insensitive, split on anything not a letter or digit).
GROUP_ALIASES = {
    "Conventional": [("conventional",)],
    "FHA": [("fha",)],
    "VA": [("va",)],
    "USDA RHS/FSA": [("usda",), ("rhs",), ("fsa",)],
    "Los Angeles County": [("los", "angeles")],
    "Santa Barbara County": [("santa", "barbara")],
}
REASON_ALIASES = {
    "1": [("debt",)],
    "2": [("employment",)],
    "3": [("credit", "history")],
    "4": [("collateral",)],
    "5": [("insufficient",)],
    "6": [("unverifiable",)],
    "7": [("incomplete",)],
    "8": [("mortgage", "insurance")],
    "9": [("other",)],
}
STATUS_ALIASES = {
    "exempt": [("exempt",)],
    "not_applicable": [("not", "applicable")],
    "blank": [("blank",)],
}
TOTAL_ALIASES = [("total",), ("all",)]
WITH_REASONS_ALIASES = [("reasons",)]


# --- Mapping columns to metrics -----------------------------------------------------------------

# Words in a column name that say which metric it holds (split like cell labels, so
# "avg_amount" -> {"avg", "amount"}). A column naming exactly one metric is that metric's column.
METRIC_WORDS = {
    "mean": {"mean", "avg", "average"},
    "median": {"median", "med", "p50"},
    "record_count": {"count", "cnt", "n", "num", "number", "records", "loans", "applications",
                     "total", "freq", "frequency"},
}
# Words that mark a numeric column as a code, key or sort helper, never a metric.
HELPER_WORDS = {"code", "type", "part", "section", "sort", "order", "rank", "id", "key", "position",
                "slot", "county", "reason", "status", "row", "label", "seq", "index", "idx", "helper"}

# row_type values (the domain rules' denial result shape) and the item kinds they may hold.
ROW_TYPE_KINDS = {"reason": {"reason"}, "no_reason_status": {"status"}, "total": {"total"}}


@dataclass
class Item:
    name: str                         # e.g. "reason 3", "group 06037", "total"
    kind: str                         # group, reason, status, total, with_reasons, result
    metrics: dict                     # metric name -> (expected value, tolerance)
    codes: tuple = ()                 # codes that identify the item (as int or digit string)
    aliases: list = field(default_factory=list)
    keyed: bool = True                # False: a single unkeyed row (plain counts, one-row stats)
    required: bool = True

    def describe(self):
        values = ", ".join(f"{name}={value!r}" for name, (value, _) in self.metrics.items())
        return f"{self.name} ({values})"


@dataclass
class Comparison:
    problems: list                    # empty: the rows hold exactly the expected numbers
    mapping: dict                     # metric -> column name used
    how: dict                         # metric -> "named", "only numeric column" or "guessed"
    note: str = ""                    # why a mapping is uncertain

    @property
    def uncertain(self):
        return [metric for metric, how in self.how.items() if how == "guessed"]


def _is_number(value):
    return isinstance(value, Number) and not isinstance(value, bool)


def _words(value):
    return set(re.findall(r"[a-z0-9]+", str(value).lower()))


def column_role(name):
    """("metric", {metrics}) when the name names metrics, ("helper", None), or ("unnamed", None)."""
    words = _words(name)
    metrics = {metric for metric, metric_words in METRIC_WORDS.items() if words & metric_words}
    if metrics:
        return "metric", metrics
    if words & HELPER_WORDS:
        return "helper", None
    return "unnamed", None


def _numeric_columns(columns, rows):
    """Indexes of columns whose non-null values are all numbers.

    A column with no values (an empty result) counts, so its name can still map it: an empty
    result for "how many ..." then fails as a missing row rather than as an unmappable column.
    """
    return [i for i in range(len(columns))
            if all(_is_number(row[i]) for row in rows if row[i] is not None)]


def map_metrics(columns, rows, metrics):
    """(clear mapping {metric: column index}, how {metric: how}, unresolved metrics, candidate columns).

    A metric is mapped clearly when exactly one numeric column names it, or, for the single metric
    no column names, when exactly one unnamed numeric column is left. Anything else is unresolved
    and can only be guessed from the values, from the candidate columns.
    """
    numeric = _numeric_columns(columns, rows)
    roles = {i: column_role(columns[i]) for i in numeric}
    named = {metric: [i for i in numeric if roles[i] == ("metric", {metric})] for metric in metrics}
    ambiguous = [i for i in numeric if roles[i][0] == "metric" and len(roles[i][1]) > 1]
    unnamed = [i for i in numeric if roles[i][0] == "unnamed"]

    mapping, how = {}, {}
    for metric in metrics:
        if len(named[metric]) == 1:
            mapping[metric], how[metric] = named[metric][0], "named"
    unresolved = [metric for metric in metrics if metric not in mapping]

    if (len(unresolved) == 1 and not named[unresolved[0]] and not ambiguous and len(unnamed) == 1):
        mapping[unresolved[0]], how[unresolved[0]] = unnamed[0], "only numeric column"
        unresolved = []

    used = set(mapping.values())
    candidates = sorted({i for metric in unresolved for i in named[metric]} | set(ambiguous) | set(unnamed))
    return mapping, how, unresolved, [i for i in candidates if i not in used]


# --- Matching result rows to expected items ---------------------------------------------------

def _names(cell, item):
    """True if the cell identifies the item by code or by label words."""
    if cell is None:
        return False
    if _is_number(cell) or (isinstance(cell, str) and cell.strip().isdigit()):
        try:
            number = float(cell)
        except ValueError:
            return False
        if number.is_integer() and any(int(number) == int(code) for code in item.codes):
            return True
    if isinstance(cell, str):
        words = _words(cell)
        return any(set(alias) <= words for alias in item.aliases)
    return False


def _metric_matches(cell, expected, tolerance):
    if not _is_number(cell):
        return False
    return abs(float(cell) - expected) <= tolerance if tolerance else float(cell) == expected


def row_matches(row, item, mapping, row_type_index=None):
    """True if each metric's column holds the item's value and another cell identifies the item."""
    if not all(_metric_matches(row[mapping[metric]], expected, tolerance)
               for metric, (expected, tolerance) in item.metrics.items()):
        return False
    if not item.keyed:
        return True

    if row_type_index is not None:
        row_type = str(row[row_type_index]).strip().lower()
        if row_type in ROW_TYPE_KINDS:
            if item.kind not in ROW_TYPE_KINDS[row_type]:
                return False
            if item.kind == "total":
                return True             # row_type 'total' identifies the total row by itself
    metric_columns = set(mapping.values())
    return any(_names(cell, item) for i, cell in enumerate(row) if i not in metric_columns)


def match_rows(rows, items, mapping, row_type_index=None):
    """Maximum one-to-one matching of rows to items. Returns {item index: row index}."""
    candidates = [[r for r, row in enumerate(rows) if row_matches(row, item, mapping, row_type_index)]
                  for item in items]
    row_owner = {}

    def augment(item_index, seen):
        for r in candidates[item_index]:
            if r in seen:
                continue
            seen.add(r)
            if r not in row_owner or augment(row_owner[r], seen):
                row_owner[r] = item_index
                return True
        return False

    for item_index in range(len(items)):
        augment(item_index, set())
    return {item_index: r for r, item_index in row_owner.items()}


def expected_items(expectation):
    """(items, reason order or None) for an answered expectation."""
    tolerance = expectation.get("mean_tolerance_dollars", 0)

    def stats(entry):
        metrics = {"record_count": (entry["record_count"], 0)}
        if "mean" in entry:
            metrics["mean"] = (entry["mean"], tolerance)
        if "median" in entry:
            metrics["median"] = (entry["median"], 0)
        return metrics

    if "groups" in expectation:
        items = [
            Item(f"group {code} {entry['label']}", "group", stats(entry), codes=(code,),
                 aliases=GROUP_ALIASES.get(entry["label"], [tuple(_words(entry["label"]))]))
            for code, entry in expectation["groups"].items()
        ]
        return items, None

    if "reason_counts" in expectation:
        items = [
            Item(f"reason {code}", "reason", {"record_count": (count, 0)}, codes=(code,),
                 aliases=REASON_ALIASES[code], required=count > 0)
            for code, count in expectation["reason_counts"].items()
        ]
        items += [
            Item(f"status {status}", "status", {"record_count": (count, 0)}, aliases=STATUS_ALIASES[status])
            for status, count in expectation["reporting_statuses"].items()
        ]
        items.append(Item("total", "total", {"record_count": (expectation["total"], 0)},
                          aliases=TOTAL_ALIASES))
        # Not asked for, but a row reporting it is correct rather than unexpected.
        items.append(Item("with_reasons", "with_reasons", {"record_count": (expectation["with_reasons"], 0)},
                          aliases=WITH_REASONS_ALIASES, required=False))
        return items, expectation["reason_order"]

    return [Item("result", "result", stats(expectation), keyed=False)], None


def _row_problems(items, reason_order, columns, rows, mapping, row_type_index):
    matched = match_rows(rows, items, mapping, row_type_index)
    problems = [f"missing {item.describe()}" for i, item in enumerate(items)
                if item.required and i not in matched]
    used_rows = set(matched.values())
    problems += [f"unexpected row {dict(zip(columns, row))}" for r, row in enumerate(rows)
                 if r not in used_rows]

    if reason_order is not None:
        position = {item.name.split()[1]: matched[i] for i, item in enumerate(items)
                    if item.kind == "reason" and i in matched}
        expected = [code for code in reason_order if code in position]
        actual = sorted(position, key=position.get)
        if actual != expected:
            problems.append(f"reason order {actual} != expected {expected}")
    return problems


def compare_rows(expectation, columns, rows):
    """Map columns to metrics, then check the rows hold exactly the expected numbers."""
    items, reason_order = expected_items(expectation)
    metrics = list(items[0].metrics)
    lowered = [str(column).strip().lower() for column in columns]
    row_type_index = lowered.index("row_type") if "row_type" in lowered else None

    mapping, how, unresolved, candidates = map_metrics(columns, rows, metrics)

    def result(problems, full_mapping, full_how, note=""):
        return Comparison(problems, {metric: columns[i] for metric, i in full_mapping.items()},
                          full_how, note)

    if not unresolved:
        return result(_row_problems(items, reason_order, columns, rows, mapping, row_type_index), mapping, how)

    if len(candidates) < len(unresolved):
        return result([f"no column for {', '.join(unresolved)} (numeric columns: "
                       f"{[columns[i] for i in _numeric_columns(columns, rows)]})"], mapping, how)

    # Guess: try every assignment of the unresolved metrics to the candidate columns.
    attempts = []
    for chosen in itertools.permutations(candidates, len(unresolved)):
        trial = {**mapping, **dict(zip(unresolved, chosen))}
        attempts.append((_row_problems(items, reason_order, columns, rows, trial, row_type_index), trial))
    fitting = [trial for problems, trial in attempts if not problems]
    guessed_how = {**how, **{metric: "guessed" for metric in unresolved}}
    note = (f"no column name clearly identifies {', '.join(unresolved)}; "
            f"candidate columns: {[columns[i] for i in candidates]}")
    if fitting:
        if len(fitting) > 1:
            note += f"; {len(fitting)} assignments fit the expected values"
        return result([], fitting[0], guessed_how, note)
    problems, trial = min(attempts, key=lambda attempt: len(attempt[0]))
    return result(problems + [f"({note}; no assignment fits)"], trial, guessed_how, note)


# --- Scoring one question ---------------------------------------------------------------------

def expected_population(question):
    population = question["population"]
    return ALL if population == "all" else Population("codes", tuple(sorted(population)))


def _check(checks, name, ok, detail=""):
    checks[name] = {"ok": bool(ok), "detail": detail}


def score(question, expectation, result):
    """{"verdict": pass | fail | review, "checks": {...}, "review": {...} or None}.

    review: the checks passed but a person must confirm something: the wording of a clarification
    or refusal, or which columns hold which metrics when that was guessed from the values.
    """
    checks = {}
    expected_status = expectation["status"]
    _check(checks, "status", result.status == expected_status,
           f"expected {expected_status}, got {result.status}"
           + (f" ({result.error.stage}/{result.error.category}: {result.error.message})" if result.error else ""))
    review = None

    if expected_status == "answered":
        population = expected_population(question)
        declared = getattr(result.reply, "population", None)
        _check(checks, "declared_population", declared == population,
               f"expected {population.describe()}, declared {declared.describe() if declared else None}")
        verified = result.population
        _check(checks, "verified_population", verified == population,
               f"expected {population.describe()}, verified {verified.describe() if verified else None}")
        if result.result is None:
            _check(checks, "result", False, "no rows were returned (the query did not run)")
        else:
            truncated = result.result.truncated
            _check(checks, "not_truncated", not truncated,
                   f"result truncated at {result.result.row_limit} rows" if truncated else "")
            comparison = compare_rows(expectation, result.result.columns, result.result.rows)
            _check(checks, "result", not comparison.problems, "; ".join(comparison.problems))
            checks["metric_mapping"] = {
                "ok": True,
                "uncertain": bool(comparison.uncertain),
                "detail": ", ".join(f"{metric} -> {column!r} ({comparison.how[metric]})"
                                    for metric, column in comparison.mapping.items()),
            }
            if comparison.uncertain:
                review = {"kind": "metric_mapping",
                          "guessed": {metric: comparison.mapping[metric] for metric in comparison.uncertain},
                          "mapping": comparison.mapping,
                          "note": comparison.note,
                          "what_to_check": "Confirm from the SQL that each guessed column holds that metric."}
    else:
        # A clarification or refusal must not have produced SQL, let alone run it.
        _check(checks, "no_sql", result.sql is None and result.result is None,
               f"SQL was produced: {result.sql}" if result.sql else "")
        reply = result.reply
        if reply is not None and reply.kind == "clarification":
            review = {"kind": "clarification", "question": reply.question, "options": list(reply.options)}
        elif reply is not None and reply.kind == "refusal":
            review = {"kind": "refusal", "reason": reply.reason, "message": reply.message}
        if review is not None:
            review["what_to_check"] = question["check"]

    passed = all(check["ok"] for check in checks.values())
    if not passed:
        verdict = "fail"
    elif review is not None or expected_status != "answered":
        verdict = "review"
    else:
        verdict = "pass"
    return {"verdict": verdict, "checks": checks, "review": review if passed else None}


# --- Running ------------------------------------------------------------------------------------

def load_inputs(questions_path=QUESTIONS_PATH, expected_path=EXPECTED_PATH):
    questions = json.loads(Path(questions_path).read_text(encoding="utf-8"))
    expected = json.loads(Path(expected_path).read_text(encoding="utf-8"))
    for question in questions:
        qid = question["id"]
        if qid not in expected:
            raise ValueError(f"{qid}: no entry in {Path(expected_path).name}")
        if expected[qid]["status"] != question["expected_status"]:
            raise ValueError(f"{qid}: expected_status differs between the question and expected results")
        if question["expected_status"] == "answered" and "population" not in question:
            raise ValueError(f"{qid}: an answered question needs a population")
        if expected[qid].get("reference_ready") is False:
            raise ValueError(f"{qid}: expected result is not ready; run eval/compute_expected.py")
    return questions, expected


def _jsonable(value):
    if isinstance(value, Decimal):
        return float(value)
    return str(value)


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _git_commit():
    try:
        commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True,
                                text=True, check=True).stdout.strip()
        dirty = bool(subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, capture_output=True,
                                    text=True, check=True).stdout.strip())
        return {"commit": commit, "dirty": dirty}
    except (OSError, subprocess.CalledProcessError):
        return {"commit": None, "dirty": None}


def run_question(question, expectation, *, guard, model, context, run_id):
    recorder = MemoryRecorder()
    result = answer_question(question["question"], guard=guard, model=model, context=context,
                             recorder=recorder)
    rows = result.result
    return {
        "run_id": run_id,
        "question_id": question["id"],
        "question": question["question"],
        "expected_status": expectation["status"],
        "expected_population": question.get("population"),
        "score": score(question, expectation, result),
        "pipeline": recorder.entries[0],      # SQL, prompt version, latency, usage, raw reply, error
        "reply": None if result.reply is None else asdict(result.reply),
        "columns": None if rows is None else rows.columns,
        "rows": None if rows is None else [list(row) for row in rows.rows],
    }


def _usage_totals(records):
    totals = {}
    for record in records:
        for name, value in (record["pipeline"].get("usage") or {}).items():
            if value is not None:
                totals[name] = totals.get(name, 0) + value
    return totals


def summarize(records, *, run_id, mode, model, context, started_at, wall_seconds,
              questions_path=QUESTIONS_PATH, expected_path=EXPECTED_PATH):
    verdicts = {record["question_id"]: record["score"]["verdict"] for record in records}
    latencies = [record["pipeline"]["model_latency_seconds"] for record in records
                 if record["pipeline"]["model_latency_seconds"] is not None]
    return {
        "run_id": run_id,
        "mode": mode,
        "started_at": started_at,
        "wall_seconds": wall_seconds,
        "model": model.name,
        "effort": model.effort,
        "prompt_version": context.version,
        "git": _git_commit(),
        "inputs": {"questions": Path(questions_path).name, "questions_sha256": _sha256(questions_path),
                   "expected": Path(expected_path).name, "expected_sha256": _sha256(expected_path)},
        "counts": {verdict: list(verdicts.values()).count(verdict) for verdict in ("pass", "fail", "review")},
        "verdicts": verdicts,
        "failed": {
            record["question_id"]: {name: check["detail"] for name, check in record["score"]["checks"].items()
                                    if not check["ok"]}
            for record in records if record["score"]["verdict"] == "fail"
        },
        "to_review": {record["question_id"]: {"question": record["question"], "review": record["score"]["review"]}
                      for record in records if record["score"]["verdict"] == "review"},
        "usage_totals": _usage_totals(records),
        "model_latency_seconds": {"total": sum(latencies), "max": max(latencies, default=None)},
        "total_seconds": sum(record["pipeline"]["total_seconds"] for record in records),
    }


def run(questions, expected, *, guard, model, context, out_dir, mode,
        questions_path=QUESTIONS_PATH, expected_path=EXPECTED_PATH):
    started_at = datetime.now(timezone.utc)
    run_id = f"{started_at:%Y%m%dT%H%M%SZ}-{mode}-{uuid.uuid4().hex[:6]}"
    run_dir = Path(out_dir) / run_id
    run_dir.mkdir(parents=True)
    start = time.monotonic()

    records = []
    with open(run_dir / "records.jsonl", "w", encoding="utf-8") as file:
        for question in questions:
            record = run_question(question, expected[question["id"]], guard=guard, model=model,
                                  context=context, run_id=run_id)
            # One line per question as soon as it finishes, so a failed run keeps what it has.
            file.write(json.dumps(record, default=_jsonable) + "\n")
            file.flush()
            records.append(record)
            report_line(record)

    summary = summarize(records, run_id=run_id, mode=mode, model=model, context=context,
                        started_at=started_at.isoformat(), wall_seconds=time.monotonic() - start,
                        questions_path=questions_path, expected_path=expected_path)
    (run_dir / "summary.json").write_text(json.dumps(summary, indent=2, default=_jsonable) + "\n",
                                          encoding="utf-8")
    return run_dir, records, summary


def report_line(record):
    verdict = record["score"]["verdict"]
    status = record["pipeline"]["status"]
    line = f"{record['question_id']}  {verdict.upper():6}  {status}"
    if verdict == "fail":
        failed = [f"{name}: {check['detail']}" for name, check in record["score"]["checks"].items()
                  if not check["ok"]]
        line += "\n" + "\n".join(f"      - {problem}" for problem in failed)
    elif verdict == "review":
        review = record["score"]["review"]
        if review["kind"] == "metric_mapping":
            line += f"\n      guessed columns: {review['guessed']} ({review['note']})"
        elif review["kind"] == "clarification":
            line += f"\n      wording: {review['question']}"
        else:
            line += f"\n      wording: ({review['reason']}) {review['message']}"
    print(line)


def load_replies(path, questions):
    """FakeModel keyed by question text, from a JSON file of {question id: model reply}."""
    replies = json.loads(Path(path).read_text(encoding="utf-8"))
    missing = [question["id"] for question in questions if question["id"] not in replies]
    if missing:
        raise SystemExit(f"{path}: no scripted reply for {', '.join(missing)}")
    return FakeModel({question["question"]: replies[question["id"]] for question in questions},
                     name="fake-model (scripted replies)")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--replies", type=Path, help="offline: scripted model replies, {question id: reply}")
    mode.add_argument("--live", action="store_true", help="call the live model (one charged call per question)")
    parser.add_argument("--only", help="comma-separated question ids, e.g. q01,q10")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT_DIR, help="directory for run folders")
    parser.add_argument("--questions", type=Path, default=QUESTIONS_PATH, help="questions file")
    parser.add_argument("--expected", type=Path, default=EXPECTED_PATH, help="expected results file")
    parser.add_argument("--model", choices=sorted(EVAL_MODELS),
                        help="live model: " + ", ".join(f"{key} = {value}" for key, value in EVAL_MODELS.items())
                             + " (default sonnet)")
    args = parser.parse_args(argv)
    if args.model and not args.live:
        parser.error("--model applies only to --live")

    questions, expected = load_inputs(args.questions, args.expected)
    if args.only:
        wanted = [qid.strip() for qid in args.only.split(",") if qid.strip()]
        unknown = set(wanted) - {question["id"] for question in questions}
        if unknown:
            raise SystemExit(f"unknown question ids: {', '.join(sorted(unknown))}")
        questions = [question for question in questions if question["id"] in wanted]

    if not DB_PATH.exists():
        raise SystemExit(f"{DB_PATH} not found; run scripts/build_db.py first")
    guard = SqlGuard(DB_PATH)
    context = build_prompt_context(guard.schema)
    if args.live:
        try:
            model = AnthropicModel(model=EVAL_MODELS[args.model or "sonnet"])
        except ModelError as error:
            raise SystemExit(f"Error ({error.category}): {error.message}")
    else:
        model = load_replies(args.replies, questions)

    run_dir, _, summary = run(questions, expected, guard=guard, model=model, context=context,
                              out_dir=args.out, mode="live" if args.live else "offline",
                              questions_path=args.questions, expected_path=args.expected)
    counts = summary["counts"]
    print(f"\n{counts['pass']} passed, {counts['fail']} failed, {counts['review']} to review "
          f"(model {summary['model']}, prompt {summary['prompt_version']})")
    if summary["usage_totals"]:
        print("Tokens: " + ", ".join(f"{name}={value:,}" for name, value in summary["usage_totals"].items()))
    print(f"Saved to {run_dir}")
    return 1 if counts["fail"] else 0


if __name__ == "__main__":
    sys.exit(main())
