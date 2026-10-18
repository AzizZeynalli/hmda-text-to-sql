"""Tests for backend/prompt.py and backend/reply.py. The prompt tests need data/hmda.duckdb."""
import copy
import json
import shutil
from pathlib import Path

import pytest

from population import ALL, NONE, Population
from prompt import CONTEXT_DIR, build_prompt_context, check_descriptions, load_descriptions
from reply import REFUSAL_REASONS, REPLY_SCHEMA, ReplyError, parse_reply
from sql_guard import ALLOWED_FUNCTIONS, SqlGuard

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "hmda.duckdb"
needs_db = pytest.mark.skipif(not DB_PATH.exists(), reason="run scripts/build_db.py first")


@pytest.fixture(scope="module")
def live_schema():
    return SqlGuard(DB_PATH).schema


# --- Schema descriptions and the system prompt ----------------------------------------------

@needs_db
def test_descriptions_cover_exactly_the_live_schema(live_schema):
    assert check_descriptions(load_descriptions(), live_schema) == []


@needs_db
def test_description_problems_are_reported(live_schema):
    descriptions = copy.deepcopy(load_descriptions())
    columns = descriptions["tables"]["applications"]["columns"]
    del columns["loan_amount"]
    columns["credit_score"] = {"description": "invented"}
    columns["loan_type"]["labels"] = "loan_purpose_labels"
    del descriptions["tables"]["denial_reason_labels"]
    problems = check_descriptions(descriptions, live_schema)
    assert "column applications.loan_amount is not described" in problems
    assert "described column applications.credit_score is not in the database" in problems
    assert "column applications.loan_type names unknown label table loan_purpose_labels" in problems
    assert "table denial_reason_labels is not described" in problems


@needs_db
def test_system_prompt_contents(live_schema):
    system = build_prompt_context(live_schema).system
    for table, columns in live_schema.items():
        assert f"### {table}" in system
        for column, data_type in columns.items():
            assert f"- {column} ({data_type}" in system
    for function in ALLOWED_FUNCTIONS:
        assert function in system
    for reason in REFUSAL_REASONS:
        assert reason in system
    assert (CONTEXT_DIR / "domain_rules.md").read_text(encoding="utf-8").strip() in system
    assert "TODO" not in system


@needs_db
def test_prompt_version_tracks_the_context(live_schema, tmp_path):
    first = build_prompt_context(live_schema)
    assert build_prompt_context(live_schema) == first
    shutil.copytree(CONTEXT_DIR, tmp_path / "context")
    rules = tmp_path / "context" / "domain_rules.md"
    rules.write_text(rules.read_text(encoding="utf-8") + "\n- One more rule.\n", encoding="utf-8")
    assert build_prompt_context(live_schema, tmp_path / "context").version != first.version


@needs_db
def test_mismatched_descriptions_stop_the_prompt_build(live_schema, tmp_path):
    shutil.copytree(CONTEXT_DIR, tmp_path / "context")
    schema = tmp_path / "context" / "schema.toml"
    schema.write_text(schema.read_text(encoding="utf-8").replace("columns.slot]", "columns.position]"),
                      encoding="utf-8")
    with pytest.raises(ValueError, match="denial_reasons.slot is not described"):
        build_prompt_context(live_schema, tmp_path / "context")


# --- Reply schema and parsing ---------------------------------------------------------------

def _objects(schema):
    if isinstance(schema, dict):
        if schema.get("type") == "object":
            yield schema
        for value in schema.values():
            yield from _objects(value)
    elif isinstance(schema, list):
        for value in schema:
            yield from _objects(value)


def test_reply_schema_is_strict():
    for obj in _objects(REPLY_SCHEMA):
        assert obj["additionalProperties"] is False
        assert sorted(obj["required"]) == sorted(obj["properties"])


def wrap(reply):
    return json.dumps({"reply": reply})


SQL_REPLY = {"kind": "sql", "sql": "SELECT 1", "population": {"scope": "codes", "action_taken": [3, 1, 3]},
             "assumptions": ["Originated loans only"], "explanation": "Counts records."}


def test_parses_each_reply_kind():
    sql = parse_reply(wrap(SQL_REPLY))
    assert sql.population == Population("codes", (1, 3)) and sql.assumptions == ("Originated loans only",)
    clarification = parse_reply(wrap({"kind": "clarification", "question": "Which?", "options": ["a", "b"]}))
    assert clarification.options == ("a", "b")
    refusal = parse_reply(wrap({"kind": "refusal", "reason": "unknown_field", "message": "No credit score."}))
    assert refusal.reason == "unknown_field"
    for scope, expected in (("all", ALL), ("none", NONE)):
        reply = dict(SQL_REPLY, population={"scope": scope, "action_taken": []})
        assert parse_reply(wrap(reply)).population == expected


@pytest.mark.parametrize("text", [
    "",
    "not json",
    json.dumps({"kind": "sql"}),
    wrap({"kind": "answer", "text": "There were 5 denials."}),
    wrap({k: v for k, v in SQL_REPLY.items() if k != "population"}),
    wrap(dict(SQL_REPLY, sql="  ")),
    wrap(dict(SQL_REPLY, answer="There were 5 denials.")),
    wrap(dict(SQL_REPLY, population={"scope": "codes", "action_taken": []})),
    wrap(dict(SQL_REPLY, population={"scope": "all", "action_taken": [1]})),
    wrap(dict(SQL_REPLY, population={"scope": "codes", "action_taken": [True]})),
    wrap(dict(SQL_REPLY, population={"scope": "some", "action_taken": []})),
    wrap({"kind": "refusal", "reason": "too_hard", "message": "No."}),
])
def test_rejects_malformed_replies(text):
    with pytest.raises(ReplyError):
        parse_reply(text)
