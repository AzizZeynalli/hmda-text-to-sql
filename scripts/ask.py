"""Ask one question through the pipeline with the live model (one API call, no retries).

Usage: .venv/bin/python scripts/ask.py "what is the average loan amount by loan type" [--save PATH]

Prints the status, the model's reply, the SQL, the guard and population outcomes, and the rows.
The request is recorded in data/logs/requests.jsonl. --save also writes the full result, rows
included, as JSON (for comparing with the reference checks).
"""
import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from model_client import AnthropicModel, ModelError  # noqa: E402
from pipeline import answer_question  # noqa: E402
from prompt import build_prompt_context  # noqa: E402
from request_log import DEFAULT_LOG_PATH, JsonlRecorder  # noqa: E402
from sql_guard import SqlGuard  # noqa: E402

DB_PATH = ROOT / "data" / "hmda.duckdb"

PASSED_GUARD = {"answered", "population_unverified", "population_mismatch", "execution_failed"}


def print_result(result):
    print(f"Status: {result.status}")
    reply = result.reply
    if reply is not None and reply.kind == "clarification":
        print(f"Clarifying question: {reply.question}")
        for option in reply.options:
            print(f"  - {option}")
    elif reply is not None and reply.kind == "refusal":
        print(f"Refusal ({reply.reason}): {reply.message}")
    elif reply is not None:
        print(f"Explanation: {reply.explanation}")
        for assumption in reply.assumptions:
            print(f"Assumption: {assumption}")
        print(f"Declared population: {reply.population.describe()}")
        print("\nSQL:\n" + reply.sql.strip() + "\n")
        print("Guard: " + ("accepted" if result.status in PASSED_GUARD
                           else f"rejected ({result.error.category}: {result.error.message})"))
        if result.status in PASSED_GUARD:
            print("Population check: " + (f"verified, {result.population.describe()}" if result.population
                                          else f"{result.error.category}: {result.error.message}"))
    if result.error is not None and result.status not in {"sql_rejected", "population_unverified",
                                                          "population_mismatch"}:
        print(f"Error ({result.error.stage}/{result.error.category}): {result.error.message}")
    if result.answer_text:
        print("\nAnswer:\n" + result.answer_text)
    elif result.answer_note:
        print(f"\nAnswer: {result.answer_note}")
    if result.result is not None:
        rows = result.result
        print(f"\nRows ({len(rows.rows)}{', truncated' if rows.truncated else ''}):")
        print(" | ".join(rows.columns))
        for row in rows.rows:
            print(" | ".join("NULL" if value is None else str(value) for value in row))


def to_json(result):
    reply = result.reply
    return {
        "id": result.id,
        "question": result.question,
        "status": result.status,
        "reply": None if reply is None else asdict(reply),
        "population": None if result.population is None else asdict(result.population),
        "error": None if result.error is None else asdict(result.error),
        "columns": None if result.result is None else result.result.columns,
        "rows": None if result.result is None else [list(row) for row in result.result.rows],
        "truncated": None if result.result is None else result.result.truncated,
        "answer_text": result.answer_text,
        "answer_note": result.answer_note,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("question")
    parser.add_argument("--save", type=Path, help="write the full result (with rows) as JSON")
    args = parser.parse_args()

    guard = SqlGuard(DB_PATH)
    context = build_prompt_context(guard.schema)
    try:
        model = AnthropicModel()
    except ModelError as error:
        print(f"Error ({error.category}): {error.message}")
        return 1

    result = answer_question(args.question, guard=guard, model=model, context=context,
                             recorder=JsonlRecorder())
    print_result(result)
    print(f"\nRecorded in {DEFAULT_LOG_PATH.relative_to(ROOT)} (id {result.id}, prompt {context.version})")
    if args.save:
        args.save.write_text(json.dumps(to_json(result), indent=2, default=str), encoding="utf-8")
    return 0 if result.status in {"answered", "clarification", "refused"} else 1


if __name__ == "__main__":
    sys.exit(main())
