"""Tests for backend/pipeline.py and backend/model_client.py, offline with FakeModel or stub clients.

Need data/hmda.duckdb (scripts/build_db.py) and the raw CSV for the reference values.
"""
import contextlib
import io
import json
import math
from pathlib import Path
from types import SimpleNamespace

import anthropic
import httpx2
import pytest

import compare_sql_to_reference as baseline
import model_client
import reference_checks
from model_client import AnthropicModel, FakeModel, ModelError, ModelResponse, read_api_key
from pipeline import answer_question
from population import Population
from prompt import build_prompt_context
from reply import REPLY_SCHEMA
from request_log import JsonlRecorder, MemoryRecorder
from sql_guard import SqlGuard

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "hmda.duckdb"

pytestmark = pytest.mark.skipif(not DB_PATH.exists(), reason="run scripts/build_db.py first")

# Denial reasons and reporting-status totals in one query, as the domain rules ask for.
COMBINED_DENIAL_SQL = """
SELECT 1 AS section, 'reason' AS row_type, CAST(d.reason_code AS VARCHAR) AS code, l.label,
       count(DISTINCT d.row_id) AS records
FROM denial_reasons AS d
JOIN applications AS a ON a.row_id = d.row_id
JOIN denial_reason_labels AS l ON l.code = d.reason_code
WHERE a.action_taken = 3
GROUP BY d.reason_code, l.label
UNION ALL
SELECT 2, 'no_reason_status', 'exempt', 'Exempt (code 1111)', count(*)
FROM applications AS a WHERE a.action_taken = 3 AND a.denial_reason_status = 'exempt'
UNION ALL
SELECT 2, 'no_reason_status', 'not_applicable', 'Not applicable (code 10)', count(*)
FROM applications AS a WHERE a.action_taken = 3 AND a.denial_reason_status = 'not_applicable'
UNION ALL
SELECT 2, 'no_reason_status', 'blank', 'Blank', count(*)
FROM applications AS a WHERE a.action_taken = 3 AND a.denial_reason_status = 'blank'
UNION ALL
SELECT 3, 'total', NULL, 'All denied records', count(*)
FROM applications AS a WHERE a.action_taken = 3
ORDER BY section, records DESC, code
"""


@pytest.fixture(scope="module")
def guard():
    return SqlGuard(DB_PATH)


@pytest.fixture(scope="module")
def context(guard):
    return build_prompt_context(guard.schema)


@pytest.fixture(scope="module")
def reference():
    with contextlib.redirect_stdout(io.StringIO()):
        return {
            "amounts": reference_checks.check_loan_amounts()["originated"],
            "denials": reference_checks.check_denial_reasons()["denied"],
        }


def sql_reply(sql, scope="codes", codes=(1,)):
    return {"reply": {"kind": "sql", "sql": sql,
                      "population": {"scope": scope, "action_taken": list(codes)},
                      "assumptions": ["Default population"], "explanation": "Computes the requested figures."}}


def ask(guard, context, reply, question="test question"):
    model = FakeModel({question: reply})
    recorder = MemoryRecorder()
    result = answer_question(question, guard=guard, model=model, context=context, recorder=recorder)
    assert len(model.calls) == 1, "every question gets exactly one model call"
    assert model.calls[0] == (context.system, question)
    assert len(recorder.entries) == 1
    return result, recorder.entries[0]


# --- Answered queries match the independent reference values ------------------------------

def test_average_loan_amount_is_answered_from_execution(guard, context, reference):
    result, record = ask(guard, context, sql_reply(baseline.AVERAGE_LOAN_AMOUNT_SQL))
    assert result.status == "answered" and result.error is None
    assert result.population == Population("codes", (1,))
    actual = {str(code): (count, mean, median) for code, _, count, mean, median in result.result.rows}
    for code, stats in reference["amounts"].items():
        count, mean, median = actual[code]
        assert count == stats["count"] and median == stats["median"]
        assert math.isclose(mean, stats["mean"], rel_tol=0, abs_tol=baseline.MEAN_TOLERANCE_DOLLARS)

    assert record["status"] == "answered"
    assert record["sql"] == baseline.AVERAGE_LOAN_AMOUNT_SQL
    assert record["prompt_version"] == context.version
    assert record["declared_population"] == record["population"] == {"scope": "codes", "codes": [1]}
    assert record["result"]["row_count"] == 4 and record["result"]["truncated"] is False
    assert json.loads(record["raw_reply"]) == sql_reply(baseline.AVERAGE_LOAN_AMOUNT_SQL)
    assert "rows" not in record["result"]


def test_combined_denial_query_accounts_for_every_record(guard, context, reference):
    result, _ = ask(guard, context, sql_reply(COMBINED_DENIAL_SQL, codes=(3,)))
    assert result.status == "answered"
    assert result.population == Population("codes", (3,))
    assert result.result.columns == ["section", "row_type", "code", "label", "records"]
    rows = result.result.rows
    expected = reference["denials"]

    reasons = [(code, records) for _, row_type, code, _, records in rows if row_type == "reason"]
    assert reasons == [(code, count) for code, count in expected["reasons"].items() if count]
    statuses = {code: records for _, row_type, code, _, records in rows if row_type == "no_reason_status"}
    assert statuses == {"exempt": expected["exempt"], "not_applicable": expected["not_applicable"],
                        "blank": expected["blank"]}
    assert statuses["not_applicable"] == 0 and statuses["blank"] == 0   # zero rows are still returned
    totals = [records for _, row_type, _, _, records in rows if row_type == "total"]
    assert totals == [expected["records"]]
    # Nothing is lost: records with reasons plus records without reasons make up the total.
    assert expected["with_reasons"] + sum(statuses.values()) == totals[0]


# --- Answer text is written by code from the executed rows ----------------------------------

# The SQL from the live smoke test (docs/llm-smoke-tests.md, run 1); its column names match the
# loan-amount summary.
LIVE_LOAN_AMOUNT_SQL = """
SELECT lt.label AS loan_type, a.loan_type AS loan_type_code, AVG(a.loan_amount) AS mean_loan_amount,
       MEDIAN(a.loan_amount) AS median_loan_amount, COUNT(*) AS record_count
FROM applications a JOIN loan_type_labels lt ON lt.code = a.loan_type
WHERE a.action_taken = 1 GROUP BY lt.label, a.loan_type ORDER BY a.loan_type
"""


def test_loan_amount_answer_text_matches_reference(guard, context, reference):
    result, record = ask(guard, context, sql_reply(LIVE_LOAN_AMOUNT_SQL))
    assert result.status == "answered" and result.answer_note is None
    lines = result.answer_text.splitlines()
    assert lines[0] == "Record scope: originated loans (action_taken = 1). Other query filters are shown in the SQL."
    for code, label in reference_checks.loan_types.items():
        stats = reference["amounts"][code]
        expected = (f"{label}: mean loan amount ${stats['mean']:,.0f}, median ${stats['median']:,.0f}, "
                    f"across {stats['count']:,} originated loans.")
        assert expected in lines
    assert record["answer_text"] == result.answer_text and record["answer_note"] is None


# The SQL from the live denial rerun (docs/llm-smoke-tests.md, run 3), line breaks added.
LIVE_DENIAL_SQL = """
SELECT 'reason' AS row_type, 1 AS sort_group, CAST(d.reason_code AS INTEGER) AS reason_code, l.label AS label, COUNT(DISTINCT a.row_id) AS record_count FROM applications a JOIN denial_reasons d ON d.row_id = a.row_id JOIN denial_reason_labels l ON l.code = d.reason_code WHERE a.action_taken = 3 GROUP BY d.reason_code, l.label
UNION ALL
SELECT 'no_reason_status' AS row_type, 2 AS sort_group, CAST(NULL AS INTEGER) AS reason_code, 'exempt' AS label, COUNT(*) AS record_count FROM applications WHERE action_taken = 3 AND denial_reason_status = 'exempt'
UNION ALL
SELECT 'no_reason_status' AS row_type, 2 AS sort_group, CAST(NULL AS INTEGER) AS reason_code, 'not_applicable' AS label, COUNT(*) AS record_count FROM applications WHERE action_taken = 3 AND denial_reason_status = 'not_applicable'
UNION ALL
SELECT 'no_reason_status' AS row_type, 2 AS sort_group, CAST(NULL AS INTEGER) AS reason_code, 'blank' AS label, COUNT(*) AS record_count FROM applications WHERE action_taken = 3 AND denial_reason_status = 'blank'
UNION ALL
SELECT 'total' AS row_type, 3 AS sort_group, CAST(NULL AS INTEGER) AS reason_code, 'total denied applications' AS label, COUNT(*) AS record_count FROM applications WHERE action_taken = 3 ORDER BY sort_group, record_count DESC, reason_code
"""


def test_denial_answer_text_matches_reference(guard, context, reference):
    result, record = ask(guard, context, sql_reply(LIVE_DENIAL_SQL, codes=(3,)))
    assert result.status == "answered" and result.answer_note is None
    labels = dict(guard.validate_and_run("SELECT code, label FROM denial_reason_labels").rows)
    expected = reference["denials"]
    reason_lines = [f"{labels[int(code)]}: {count:,} records."
                    for code, count in expected["reasons"].items() if count]
    assert result.answer_text.splitlines() == [
        "Denied applications only (action_taken = 3). Other filters are shown in the SQL.",
        f"Total matching denied records: {expected['records']:,}",
        *reason_lines,
        f"Without reported reasons: {expected['exempt']:,} exempt, "
        f"{expected['not_applicable']:,} not applicable, {expected['blank']:,} blank.",
        "A record can cite several reasons, so reason counts overlap.",
    ]
    assert record["answer_text"] == result.answer_text


# The SQL from the live evaluation run for q12 (denied applications and denied preapprovals).
LIVE_DENIAL_WITH_PREAPPROVALS_SQL = (
    "SELECT 'reason' AS row_type, drl.label AS label, COUNT(DISTINCT a.row_id) AS record_count, 1 AS sort_group, "
    "drl.code AS sort_code FROM denial_reasons dr JOIN applications a ON a.row_id = dr.row_id JOIN "
    "denial_reason_labels drl ON drl.code = dr.reason_code WHERE a.action_taken IN (3, 7) GROUP BY drl.code, "
    "drl.label UNION ALL SELECT 'no_reason_status' AS row_type, 'exempt' AS label, COUNT(*) AS record_count, "
    "2 AS sort_group, 1 AS sort_code FROM applications WHERE action_taken IN (3, 7) AND denial_reason_status = "
    "'exempt' UNION ALL SELECT 'no_reason_status' AS row_type, 'not_applicable' AS label, COUNT(*) AS "
    "record_count, 2 AS sort_group, 2 AS sort_code FROM applications WHERE action_taken IN (3, 7) AND "
    "denial_reason_status = 'not_applicable' UNION ALL SELECT 'no_reason_status' AS row_type, 'blank' AS label, "
    "COUNT(*) AS record_count, 2 AS sort_group, 3 AS sort_code FROM applications WHERE action_taken IN (3, 7) "
    "AND denial_reason_status = 'blank' UNION ALL SELECT 'total' AS row_type, 'total' AS label, COUNT(*) AS "
    "record_count, 3 AS sort_group, 1 AS sort_code FROM applications WHERE action_taken IN (3, 7) ORDER BY "
    "sort_group, record_count DESC, sort_code"
)


def expected_denial_lines(guard, scope_line, expected):
    """Summary lines for an expected_results.json-style denial entry (reason ties broken by code)."""
    labels = dict(guard.validate_and_run("SELECT code, label FROM denial_reason_labels").rows)
    ordered = sorted((code for code, count in expected["reason_counts"].items() if count),
                     key=lambda code: (-expected["reason_counts"][code], int(code)))
    statuses = expected["reporting_statuses"]
    return [
        scope_line,
        f"Total matching denied records: {expected['total']:,}",
        *[f"{labels[int(code)]}: {expected['reason_counts'][code]:,} "
          f"{'record' if expected['reason_counts'][code] == 1 else 'records'}." for code in ordered],
        f"Without reported reasons: {statuses['exempt']:,} exempt, "
        f"{statuses['not_applicable']:,} not applicable, {statuses['blank']:,} blank.",
        "A record can cite several reasons, so reason counts overlap.",
    ]


def test_denial_with_preapprovals_answer_text_matches_expected(guard, context):
    result, _ = ask(guard, context, sql_reply(LIVE_DENIAL_WITH_PREAPPROVALS_SQL, codes=(3, 7)))
    assert result.answer_note is None
    assert result.answer_text.splitlines() == expected_denial_lines(
        guard, "Denied applications and denied preapproval requests (action_taken 3 and 7). "
               "Other filters are shown in the SQL.", EXPECTED["q12"])


def test_denied_preapprovals_answer_text_matches_expected(guard, context):
    # Expected values for action_taken 7 alone: q12 (3 and 7) minus q10 (3), both computed from the CSV.
    both, denied = EXPECTED["q12"], EXPECTED["q10"]
    expected = {
        "total": both["total"] - denied["total"],
        "reason_counts": {code: both["reason_counts"][code] - denied["reason_counts"][code]
                          for code in both["reason_counts"]},
        "reporting_statuses": {status: both["reporting_statuses"][status] - denied["reporting_statuses"][status]
                               for status in both["reporting_statuses"]},
    }
    sql = LIVE_DENIAL_WITH_PREAPPROVALS_SQL.replace("IN (3, 7)", "= 7")
    assert sql.count("= 7") == 5
    result, _ = ask(guard, context, sql_reply(sql, codes=(7,)))
    assert result.answer_note is None
    assert result.answer_text.splitlines() == expected_denial_lines(
        guard, "Denied preapproval requests only (action_taken = 7). Other filters are shown in the SQL.", expected)


def test_cli_prints_the_answer_text(guard, context, capsys):
    import ask as cli

    result, _ = ask(guard, context, sql_reply(LIVE_DENIAL_SQL, codes=(3,)))
    cli.print_result(result)
    output = capsys.readouterr().out
    assert "\nAnswer:\n" + result.answer_text in output
    assert output.index("Answer:") < output.index("Rows (13)")


@pytest.mark.parametrize("sql, codes, note", [
    # columns named differently from the summary's contract
    (baseline.AVERAGE_LOAN_AMOUNT_SQL, (1,), "No plain-language summary"),
    # denial result with columns named differently from the summary's contract (records, not record_count)
    (COMBINED_DENIAL_SQL, (3,), "No plain-language summary"),
    # more than one row per loan type (grouped by a county the result does not show)
    ("SELECT l.label AS loan_type, avg(a.loan_amount) AS mean_loan_amount, "
     "median(a.loan_amount) AS median_loan_amount, count(*) AS record_count FROM applications a "
     "JOIN loan_type_labels l ON l.code = a.loan_type WHERE a.action_taken = 1 GROUP BY 1, a.county_code",
     (1,), "No summary: The result has more than one row for the same group."),
])
def test_no_answer_text_keeps_the_rows(guard, context, sql, codes, note):
    result, record = ask(guard, context, sql_reply(sql, codes=codes))
    assert result.status == "answered" and result.result.rows
    assert result.answer_text is None and result.answer_note.startswith(note)
    assert record["answer_note"] == result.answer_note


# SQL from the live evaluation run (eval/results/20261019T083508Z-live-6e75bc), checked against the
# expectations computed from the CSV (eval/expected_results.json).
EXPECTED = json.loads((ROOT / "eval" / "expected_results.json").read_text(encoding="utf-8"))


def test_single_count_answer_text(guard, context):
    result, record = ask(guard, context, sql_reply("SELECT COUNT(*) AS record_count FROM applications",
                                                   scope="all", codes=()))
    assert result.answer_note is None
    assert result.answer_text.splitlines() == [
        "Record scope: all records (every action_taken code). Other query filters are shown in the SQL.",
        f"Matching records: {EXPECTED['q01']['record_count']:,}.",
    ]
    assert record["answer_text"] == result.answer_text


def test_application_count_answer_text(guard, context):
    # q04's SQL from the live run names its count column application_count.
    sql = "SELECT COUNT(*) AS application_count FROM applications WHERE action_taken IN (1, 2, 3, 4, 5)"
    result, _ = ask(guard, context, sql_reply(sql, codes=(1, 2, 3, 4, 5)))
    assert result.answer_note is None
    assert result.answer_text.splitlines() == [
        "Record scope: applications (action_taken 1-5). Other query filters are shown in the SQL.",
        f"Matching applications: {EXPECTED['q04']['record_count']:,}.",
    ]


def test_explicit_zero_count_answer_text(guard, context):
    sql = ("SELECT COUNT(*) AS record_count FROM applications "
           "WHERE action_taken = 1 AND loan_type = 4 AND loan_amount > 1000000000")
    result, _ = ask(guard, context, sql_reply(sql))
    assert result.answer_text.splitlines()[1] == "Matching originated loans: 0."
    assert EXPECTED["q13"]["record_count"] == 0


def test_grouped_count_answer_text(guard, context):
    sql = ("SELECT county_code, COUNT(*) AS record_count FROM applications WHERE action_taken = 1 "
           "GROUP BY county_code ORDER BY county_code")
    result, _ = ask(guard, context, sql_reply(sql))
    groups = EXPECTED["q05"]["groups"]
    assert result.answer_text.splitlines()[1:] == [
        "By county_code:",
        f"06037: {groups['06037']['record_count']:,} originated loans.",
        f"06083: {groups['06083']['record_count']:,} originated loans.",
    ]


def test_all_records_loan_amount_answer_text(guard, context):
    sql = ("SELECT l.label AS loan_type, AVG(a.loan_amount) AS mean_loan_amount, MEDIAN(a.loan_amount) AS "
           "median_loan_amount, COUNT(*) AS record_count FROM applications a JOIN loan_type_labels l ON "
           "l.code = a.loan_type GROUP BY l.label, l.code ORDER BY l.code")
    result, _ = ask(guard, context, sql_reply(sql, scope="all", codes=()))
    lines = result.answer_text.splitlines()
    assert lines[0] == "Record scope: all records (every action_taken code). Other query filters are shown in the SQL."
    for group in EXPECTED["q09"]["groups"].values():
        assert (f"{group['label']}: mean loan amount ${group['mean']:,.0f}, median ${group['median']:,.0f}, "
                f"across {group['record_count']:,} records.") in lines
    assert lines[-1] == "Depending on action_taken, an amount is the loan amount or the amount applied for."


def test_filtered_single_group_loan_amount_answer_text(guard, context):
    sql = ("SELECT ltl.label AS loan_type, AVG(a.loan_amount) AS mean_loan_amount, MEDIAN(a.loan_amount) AS "
           "median_loan_amount, COUNT(*) AS record_count FROM applications a JOIN loan_type_labels ltl ON "
           "ltl.code = a.loan_type WHERE a.action_taken = 1 AND a.loan_type = 2 AND a.county_code = '06083' "
           "GROUP BY ltl.label")
    result, _ = ask(guard, context, sql_reply(sql))
    q08 = EXPECTED["q08"]
    assert result.answer_text.splitlines()[1] == (
        f"FHA: mean loan amount ${q08['mean']:,.0f}, median ${q08['median']:,.0f}, "
        f"across {q08['record_count']:,} originated loans.")


@pytest.mark.parametrize("sql, scope, codes, note", [
    # two count columns: which one to report is not certain
    ("SELECT COUNT(*) AS record_count, COUNT(*) AS application_count FROM applications "
     "WHERE action_taken IN (1, 2, 3, 4, 5)", "codes", (1, 2, 3, 4, 5),
     "No summary: The result has more than one count column (record_count, application_count)"),
    # a count column under another name
    ("SELECT COUNT(*) AS n FROM applications", "all", (), "No plain-language summary"),
    # a second number next to the count
    ("SELECT county_code, COUNT(*) AS record_count, SUM(loan_amount) AS total_amount FROM applications "
     "GROUP BY county_code", "all", (), "No summary: total_amount must hold text labels"),
    # counts over denial_reasons: joins can repeat records
    ("SELECT l.label, COUNT(DISTINCT d.row_id) AS record_count FROM denial_reasons d JOIN applications a "
     "ON a.row_id = d.row_id JOIN denial_reason_labels l ON l.code = d.reason_code WHERE a.action_taken = 3 "
     "GROUP BY l.label", "codes", (3,), "No plain-language summary"),
    # a row_type result outside the denial summary's populations
    ("SELECT 'total' AS row_type, 'total' AS label, COUNT(*) AS record_count FROM applications "
     "WHERE action_taken = 1", "codes", (1,), "No plain-language summary"),
    # a denial result for denials incl. preapprovals that lacks the reporting statuses
    ("SELECT 'total' AS row_type, 'total' AS label, COUNT(*) AS record_count FROM applications "
     "WHERE action_taken IN (3, 7)", "codes", (3, 7), "No summary: Missing or unexpected reporting statuses."),
    # only label tables: no records to describe
    ("SELECT label, COUNT(*) AS record_count FROM loan_type_labels GROUP BY label", "none", (),
     "No plain-language summary"),
])
def test_count_and_amount_results_keep_the_table_when_unclear(guard, context, sql, scope, codes, note):
    result, _ = ask(guard, context, sql_reply(sql, scope=scope, codes=codes))
    assert result.status == "answered" and result.result.rows
    assert result.answer_text is None and result.answer_note.startswith(note)


def test_no_answer_text_for_other_statuses(guard, context):
    result, record = ask(guard, context, sql_reply("SELECT avg(credit_score) FROM applications"))
    assert result.status == "sql_rejected"
    assert result.answer_text is None and result.answer_note is None
    assert record["answer_text"] is None


# --- Clarifications and refusals run no SQL --------------------------------------------------

def test_clarification(guard, context):
    reply = {"reply": {"kind": "clarification", "question": "Originated loans or all applications?",
                       "options": ["Originated loans", "All applications"]}}
    result, record = ask(guard, context, reply)
    assert result.status == "clarification" and result.sql is None and result.result is None
    assert result.reply.options == ("Originated loans", "All applications")
    assert record["kind"] == "clarification" and record["sql"] is None


def test_refusal(guard, context):
    reply = {"reply": {"kind": "refusal", "reason": "unknown_field",
                       "message": "The data has no credit score field."}}
    result, record = ask(guard, context, reply)
    assert result.status == "refused" and result.result is None
    assert result.reply.reason == "unknown_field"
    assert record["kind"] == "refusal"


# --- Rejections end the request without a second call -----------------------------------------

def test_guard_rejection_is_not_retried(guard, context):
    result, record = ask(guard, context, sql_reply("SELECT avg(credit_score) FROM applications WHERE action_taken = 1"))
    assert result.status == "sql_rejected" and result.result is None
    assert (result.error.stage, result.error.category) == ("guard", "unknown_column")
    assert record["error"]["category"] == "unknown_column"


def test_population_mismatch(guard, context):
    result, record = ask(guard, context, sql_reply(baseline.AVERAGE_LOAN_AMOUNT_SQL, scope="all", codes=()))
    assert result.status == "population_mismatch" and result.result is None
    assert record["declared_population"] == {"scope": "all", "codes": []}


def test_population_unverified(guard, context):
    sql = "SELECT count(*) FROM applications WHERE action_taken = 1 OR loan_type = 2"
    result, _ = ask(guard, context, sql_reply(sql))
    assert result.status == "population_unverified" and result.result is None
    assert result.error.stage == "population"


def test_execution_failure(guard, context):
    result, record = ask(guard, context, sql_reply("SELECT CAST('x' AS INTEGER) AS n", scope="none", codes=()))
    assert result.status == "execution_failed"
    assert (result.error.stage, result.error.category) == ("execution", "execution_error")
    assert record["result"] is None


@pytest.mark.parametrize("reply, category", [
    ("not json", "invalid_reply"),
    ({"reply": {"kind": "sql", "sql": "SELECT 1"}}, "invalid_reply"),
    (ModelError("api_status", "HTTP 500: overloaded"), "api_status"),
    (ModelResponse(text=None, stop_reason="refusal", model="fake", stop_details={"category": "cyber"}),
     "safety_refusal"),
    (ModelResponse(text='{"reply": {"kind": "sq', stop_reason="max_tokens", model="fake"), "max_tokens"),
])
def test_model_errors(guard, context, reply, category):
    result, record = ask(guard, context, reply)
    assert result.status == "model_error" and result.result is None and result.reply is None
    assert result.error.category == category
    assert record["status"] == "model_error"


# --- The Anthropic client: one call, the right settings, the key only from .env --------------

class StubMessages:
    def __init__(self, text):
        self.text = text
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        response = SimpleNamespace(
            content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=self.text)],
            stop_reason="end_turn", stop_details=None, model="claude-sonnet-5-5",
            usage=SimpleNamespace(input_tokens=10, output_tokens=5, cache_creation_input_tokens=0,
                                  cache_read_input_tokens=0),
        )
        response._request_id = "req_test"
        return response


def stub_client(text):
    return SimpleNamespace(messages=StubMessages(text))


def test_anthropic_request_settings():
    client = stub_client(json.dumps(sql_reply("SELECT 1")))
    model = AnthropicModel(client=client)
    response = model.generate("system prompt", "the question")
    (kwargs,) = client.messages.calls
    assert kwargs["model"] == "claude-sonnet-5-5"
    assert kwargs["output_config"] == {"effort": "medium", "format": {"type": "json_schema", "schema": REPLY_SCHEMA}}
    assert kwargs["thinking"] == {"type": "adaptive"}
    assert kwargs["messages"] == [{"role": "user", "content": "the question"}]
    assert kwargs["system"][0]["text"] == "system prompt"
    assert "fallbacks" not in kwargs and "betas" not in kwargs
    assert response.text == json.dumps(sql_reply("SELECT 1"))
    assert response.request_id == "req_test" and response.usage["input_tokens"] == 10


def test_haiku_request_differs_only_in_model():
    reply = json.dumps(sql_reply("SELECT 1"))
    sonnet, haiku = stub_client(reply), stub_client(reply)
    AnthropicModel(client=sonnet).generate("system prompt", "the question")
    model = AnthropicModel(model=model_client.EVAL_MODELS["haiku"], client=haiku)
    model.generate("system prompt", "the question")
    (sonnet_kwargs,), (haiku_kwargs,) = sonnet.messages.calls, haiku.messages.calls
    assert model.name == haiku_kwargs["model"] == "claude-haiku-5-5" and model.effort == "medium"
    assert {**haiku_kwargs, "model": "claude-sonnet-5-5"} == sonnet_kwargs
    # Haiku 5.5 rejects non-default sampling parameters and prefill, and has no server-side fallback.
    assert not {"temperature", "top_p", "top_k", "fallbacks", "betas"} & set(haiku_kwargs)
    assert haiku_kwargs["messages"][-1]["role"] == "user"


SENTINEL_KEY = "sk-ant-test-sentinel-not-a-real-key"


@pytest.fixture
def env_file(tmp_path):
    path = tmp_path / ".env"
    path.write_text(f"ANTHROPIC_API_KEY={SENTINEL_KEY}\n", encoding="utf-8")
    return path


def test_client_uses_env_file_key_and_no_retries(monkeypatch, env_file):
    created = []
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kwargs: created.append(kwargs) or stub_client("{}"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-from-shell-should-be-ignored")
    AnthropicModel(env_path=env_file)
    assert created[0]["api_key"] == SENTINEL_KEY
    assert created[0]["max_retries"] == 0


def test_missing_key_is_reported_without_a_value(tmp_path):
    with pytest.raises(ModelError) as missing_file:
        read_api_key(tmp_path / ".env")
    (tmp_path / ".env").write_text("OTHER=1\n", encoding="utf-8")
    with pytest.raises(ModelError) as missing_value:
        read_api_key(tmp_path / ".env")
    assert missing_file.value.category == missing_value.value.category == "missing_api_key"


def test_api_key_is_never_recorded(monkeypatch, env_file, tmp_path, guard, context):
    reply = json.dumps(sql_reply(baseline.AVERAGE_LOAN_AMOUNT_SQL))
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kwargs: stub_client(reply))
    log = tmp_path / "requests.jsonl"
    result = answer_question("q", guard=guard, model=AnthropicModel(env_path=env_file), context=context,
                             recorder=JsonlRecorder(log))
    assert result.status == "answered"
    contents = log.read_text(encoding="utf-8")
    assert SENTINEL_KEY not in contents and SENTINEL_KEY not in repr(result)
    record = json.loads(contents)
    assert record["model"] == "claude-sonnet-5-5" and record["effort"] == "medium"
    assert record["api_request_id"] == "req_test"


def test_connection_error_is_a_model_error(guard, context):
    class FailingMessages:
        def create(self, **kwargs):
            raise anthropic.APIConnectionError(request=httpx2.Request("POST", "https://api.anthropic.com"))

    model = AnthropicModel(client=SimpleNamespace(messages=FailingMessages()))
    recorder = MemoryRecorder()
    result = answer_question("q", guard=guard, model=model, context=context, recorder=recorder)
    assert result.status == "model_error" and result.error.category == "api_connection"
    assert recorder.entries[0]["raw_reply"] is None


def test_jsonl_recorder_appends(tmp_path):
    recorder = JsonlRecorder(tmp_path / "logs" / "requests.jsonl")
    recorder.record({"id": 1})
    recorder.record({"id": 2})
    lines = (tmp_path / "logs" / "requests.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["id"] for line in lines] == [1, 2]


def test_model_module_defaults():
    assert model_client.MODEL == "claude-sonnet-5-5" and model_client.EFFORT == "medium"
    assert model_client.EVAL_MODELS == {"sonnet": "claude-sonnet-5-5", "haiku": "claude-haiku-5-5"}
