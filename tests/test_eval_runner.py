"""Tests for eval/run_eval.py, offline with FakeModel (no API key, no API calls).

The scripted replies in eval/offline_replies.json must all pass; the variations below must be
caught. Need data/hmda.duckdb (scripts/build_db.py); expectations come from
eval/expected_results.json (checked against the CSV by eval/compute_expected.py).
"""
import json
from pathlib import Path

import pytest

import run_eval
from model_client import FakeModel, ModelError, ModelResponse
from prompt import build_prompt_context
from sql_guard import SqlGuard

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "hmda.duckdb"
REPLIES_PATH = ROOT / "eval" / "offline_replies.json"

pytestmark = pytest.mark.skipif(not DB_PATH.exists(), reason="run scripts/build_db.py first")


@pytest.fixture(scope="module")
def guard():
    return SqlGuard(DB_PATH)


@pytest.fixture(scope="module")
def context(guard):
    return build_prompt_context(guard.schema)


@pytest.fixture(scope="module")
def inputs():
    questions, expected = run_eval.load_inputs()
    return {question["id"]: question for question in questions}, expected


@pytest.fixture(scope="module")
def replies():
    return json.loads(REPLIES_PATH.read_text(encoding="utf-8"))


def sql_reply(sql, codes):
    scope, action_taken = ("all", []) if codes == "all" else ("codes", list(codes))
    return {"reply": {"kind": "sql", "sql": sql,
                      "population": {"scope": scope, "action_taken": action_taken},
                      "assumptions": [], "explanation": "Computes the requested figures."}}


def evaluate(qid, reply, *, guard, context, inputs):
    questions, expected = inputs
    question = questions[qid]
    model = FakeModel({question["question"]: reply})
    record = run_eval.run_question(question, expected[qid], guard=guard, model=model,
                                   context=context, run_id="test")
    assert len(model.calls) == 1
    return record


def failed_checks(record):
    return {name for name, check in record["score"]["checks"].items() if not check["ok"]}


DENIAL_REASONS_ONLY = """
SELECT l.label, count(DISTINCT d.row_id) AS n
FROM denial_reasons AS d
JOIN applications AS a ON a.row_id = d.row_id
JOIN denial_reason_labels AS l ON l.code = d.reason_code
WHERE a.action_taken = 3
GROUP BY d.reason_code, l.label
ORDER BY n DESC, d.reason_code
"""


def denial_sql(where, order="part, record_count DESC, code"):
    """Reasons, reporting statuses and total, with record_count first and no row_type column."""
    return f"""
SELECT count(DISTINCT d.row_id) AS record_count, l.label AS what, 1 AS part, d.reason_code AS code
FROM denial_reasons AS d
JOIN applications AS a ON a.row_id = d.row_id
JOIN denial_reason_labels AS l ON l.code = d.reason_code
WHERE {where}
GROUP BY d.reason_code, l.label
UNION ALL
SELECT count(*), 'Exempt (code 1111)', 2, NULL FROM applications AS a
WHERE {where} AND a.denial_reason_status = 'exempt'
UNION ALL
SELECT count(*), 'Not applicable (code 10)', 2, NULL FROM applications AS a
WHERE {where} AND a.denial_reason_status = 'not_applicable'
UNION ALL
SELECT count(*), 'Blank', 2, NULL FROM applications AS a
WHERE {where} AND a.denial_reason_status = 'blank'
UNION ALL
SELECT count(*), 'Total denied', 3, NULL FROM applications AS a WHERE {where}
ORDER BY {order}
"""


# --- The full offline run ---------------------------------------------------------------------

def test_offline_run_passes_and_saves_every_outcome(guard, context, inputs, replies, tmp_path):
    questions, expected = inputs
    model = run_eval.load_replies(REPLIES_PATH, list(questions.values()))
    run_dir, records, summary = run_eval.run(list(questions.values()), expected, guard=guard,
                                             model=model, context=context, out_dir=tmp_path, mode="offline")

    assert summary["counts"] == {"pass": 13, "fail": 0, "review": 5}
    assert summary["prompt_version"] == context.version
    assert set(summary["to_review"]) == {"q14", "q15", "q16", "q17", "q18"}
    assert summary["to_review"]["q14"]["question"] == questions["q14"]["question"]
    assert summary["to_review"]["q14"]["review"]["kind"] == "clarification"
    assert summary["to_review"]["q15"]["review"]["message"]
    assert summary["to_review"]["q15"]["review"]["what_to_check"] == questions["q15"]["check"]

    saved = [json.loads(line) for line in (run_dir / "records.jsonl").read_text().splitlines()]
    assert [record["question_id"] for record in saved] == list(questions)
    for record in saved:
        pipeline = record["pipeline"]
        for key in ("status", "sql", "prompt_version", "model", "model_latency_seconds",
                    "total_seconds", "usage", "raw_reply", "declared_population", "population", "error"):
            assert key in pipeline
        assert pipeline["prompt_version"] == context.version
        assert record["score"]["verdict"] in {"pass", "review"}
        if record["expected_status"] == "answered":
            assert pipeline["sql"] == replies[record["question_id"]]["reply"]["sql"]
            assert record["rows"] and record["columns"]
        else:
            assert pipeline["sql"] is None and record["rows"] is None
    assert json.loads((run_dir / "summary.json").read_text())["counts"] == summary["counts"]


def test_usage_and_latency_are_totalled(guard, context, inputs, replies, tmp_path):
    questions, expected = inputs
    chosen = [questions["q01"], questions["q15"]]
    model = FakeModel({
        question["question"]: ModelResponse(
            text=json.dumps(replies[question["id"]]), stop_reason="end_turn", model="fake",
            request_id=f"req_{question['id']}", latency_seconds=1.5,
            usage={"input_tokens": 1000, "output_tokens": 200, "cache_read_input_tokens": None})
        for question in chosen
    })
    _, records, summary = run_eval.run(chosen, expected, guard=guard, model=model, context=context,
                                       out_dir=tmp_path, mode="offline")
    assert summary["usage_totals"] == {"input_tokens": 2000, "output_tokens": 400}
    assert summary["model_latency_seconds"] == {"total": 3.0, "max": 1.5}
    assert records[0]["pipeline"]["api_request_id"] == "req_q01"
    assert records[0]["pipeline"]["usage"]["input_tokens"] == 1000


# --- Answered: values, not aliases or column order --------------------------------------------

def test_aliases_column_order_and_label_cells_do_not_matter(guard, context, inputs):
    record = evaluate("q10", sql_reply(denial_sql("a.action_taken = 3"), [3]),
                      guard=guard, context=context, inputs=inputs)
    assert record["score"]["verdict"] == "pass", record["score"]

    by_name = """
    SELECT CASE county_code WHEN '06037' THEN 'Los Angeles' ELSE 'Santa Barbara' END AS place,
           count(*) AS c
    FROM applications WHERE action_taken = 1 GROUP BY county_code
    """
    record = evaluate("q05", sql_reply(by_name, [1]), guard=guard, context=context, inputs=inputs)
    assert record["score"]["verdict"] == "pass", record["score"]


def test_wrong_reason_order_fails(guard, context, inputs):
    sql = denial_sql("a.action_taken = 3", order="part, record_count ASC, code")
    record = evaluate("q10", sql_reply(sql, [3]), guard=guard, context=context, inputs=inputs)
    assert failed_checks(record) == {"result"}
    assert "reason order" in record["score"]["checks"]["result"]["detail"]


def test_missing_reporting_statuses_and_total_fail(guard, context, inputs):
    record = evaluate("q10", sql_reply(DENIAL_REASONS_ONLY, [3]), guard=guard, context=context, inputs=inputs)
    detail = record["score"]["checks"]["result"]["detail"]
    assert failed_checks(record) == {"result"}
    for missing in ("status exempt", "status not_applicable", "status blank", "total"):
        assert f"missing {missing}" in detail
    assert "missing reason" not in detail


def test_county_filter_must_apply_to_every_part(guard, context, inputs):
    # Santa Barbara reporting statuses, but county-wide reason counts and total.
    county_wide = denial_sql("a.action_taken = 3")
    sql = county_wide.replace("WHERE a.action_taken = 3 AND a.denial_reason_status",
                              "WHERE a.action_taken = 3 AND a.county_code = '06083' AND a.denial_reason_status")
    assert sql.count("06083") == 3
    record = evaluate("q11", sql_reply(sql, [3]), guard=guard, context=context, inputs=inputs)
    detail = record["score"]["checks"]["result"]["detail"]
    assert failed_checks(record) == {"result"}
    assert "missing reason 1" in detail and "missing total" in detail
    assert "missing status" not in detail


def test_default_population_instead_of_requested_one_fails(guard, context, inputs, replies):
    # q09 asks for all records; answering with originations only must fail on population and values.
    record = evaluate("q09", replies["q07"], guard=guard, context=context, inputs=inputs)
    assert failed_checks(record) == {"declared_population", "verified_population", "result"}

    # q12 includes denied preapprovals; action 3 alone gets the population and the 4/7 order wrong.
    record = evaluate("q12", replies["q10"], guard=guard, context=context, inputs=inputs)
    assert failed_checks(record) == {"declared_population", "verified_population", "result"}


def test_declared_population_differing_from_sql_fails(guard, context, inputs):
    sql = "SELECT count(*) FROM applications"
    record = evaluate("q01", sql_reply(sql, [1]), guard=guard, context=context, inputs=inputs)
    assert record["pipeline"]["status"] == "population_mismatch"
    assert {"status", "declared_population", "verified_population", "result"} == failed_checks(record)


def test_explicit_zero_required(guard, context, inputs):
    no_rows = """
    SELECT loan_type, count(*) AS n FROM applications
    WHERE action_taken = 1 AND loan_type = 4 AND loan_amount > 1000000000 GROUP BY loan_type
    """
    record = evaluate("q13", sql_reply(no_rows, [1]), guard=guard, context=context, inputs=inputs)
    assert failed_checks(record) == {"result"}
    assert "missing result (record_count=0)" in record["score"]["checks"]["result"]["detail"]


def test_extra_rows_fail(guard, context, inputs):
    by_county = "SELECT county_code, count(*) FROM applications GROUP BY county_code"
    record = evaluate("q02", sql_reply(by_county, "all"), guard=guard, context=context, inputs=inputs)
    assert failed_checks(record) == {"result"}
    assert "unexpected row" in record["score"]["checks"]["result"]["detail"]


def test_mean_tolerance(inputs):
    _, expected = inputs
    q08 = expected["q08"]
    columns = ["mean", "median", "count"]
    within = run_eval.compare_rows(q08, columns, [[q08["mean"] + 0.004, q08["median"], q08["record_count"]]])
    assert within.problems == [] and not within.uncertain
    outside = run_eval.compare_rows(q08, columns, [[q08["mean"] + 0.01, q08["median"], q08["record_count"]]])
    assert outside.problems and outside.problems[0].startswith("missing result")


def test_identifying_cell_cannot_be_the_metric():
    keyed = run_eval.Item("group 2", "group", {"record_count": (2, 0)}, codes=("2",))
    assert not run_eval.row_matches([2], keyed, {"record_count": 0})
    assert run_eval.row_matches(["2", 2], keyed, {"record_count": 1})


# --- Answered: numbers must be in the columns that represent the metric -----------------------

Q08_FILTER = "WHERE action_taken = 1 AND county_code = '06083' AND loan_type = 2"


def test_swapped_mean_and_median_fail(guard, context, inputs):
    swapped = f"""
    SELECT median(loan_amount) AS mean_loan_amount, avg(loan_amount) AS median_loan_amount,
           count(*) AS record_count
    FROM applications {Q08_FILTER}
    """
    record = evaluate("q08", sql_reply(swapped, [1]), guard=guard, context=context, inputs=inputs)
    assert record["score"]["verdict"] == "fail"
    assert failed_checks(record) == {"result"}

    grouped = """
    SELECT l.label AS loan_type, count(*) AS record_count,
           median(a.loan_amount) AS avg_amount, avg(a.loan_amount) AS med_amount
    FROM applications AS a JOIN loan_type_labels AS l ON l.code = a.loan_type
    WHERE a.action_taken = 1
    GROUP BY l.label
    """
    record = evaluate("q07", sql_reply(grouped, [1]), guard=guard, context=context, inputs=inputs)
    assert record["score"]["verdict"] == "fail"
    assert failed_checks(record) == {"result"}


@pytest.mark.parametrize("count_name, helper_name", [
    ("record_count", "row_order"),    # the count column is named
    ("x", "sort_key"),                # the count column is the only non-helper numeric column
])
def test_wrong_count_with_expected_value_in_helper_column_fails(guard, context, inputs, count_name, helper_name):
    # count(DISTINCT loan_amount) is the wrong count; count(*) in the helper column is the expected one.
    sql = f"SELECT count(DISTINCT loan_amount) AS {count_name}, count(*) AS {helper_name} FROM applications"
    record = evaluate("q01", sql_reply(sql, "all"), guard=guard, context=context, inputs=inputs)
    assert record["rows"][0][1] == inputs[1]["q01"]["record_count"]
    assert record["score"]["verdict"] == "fail"
    assert failed_checks(record) == {"result"}
    assert f"record_count -> {count_name!r}" in record["score"]["checks"]["metric_mapping"]["detail"]


def test_wrong_group_count_with_expected_value_in_helper_column_fails(guard, context, inputs):
    sql = """
    SELECT l.label, count(DISTINCT a.loan_amount) AS record_count, count(*) AS rank_helper,
           avg(a.loan_amount) AS mean_loan_amount, median(a.loan_amount) AS median_loan_amount
    FROM applications AS a JOIN loan_type_labels AS l ON l.code = a.loan_type
    WHERE a.action_taken = 1
    GROUP BY l.label
    """
    record = evaluate("q07", sql_reply(sql, [1]), guard=guard, context=context, inputs=inputs)
    assert record["score"]["verdict"] == "fail"
    assert failed_checks(record) == {"result"}


def test_unclear_column_names_are_guessed_and_marked_for_review(guard, context, inputs):
    sql = f"SELECT avg(loan_amount) AS a, median(loan_amount) AS b, count(*) AS c FROM applications {Q08_FILTER}"
    record = evaluate("q08", sql_reply(sql, [1]), guard=guard, context=context, inputs=inputs)
    score = record["score"]
    assert score["verdict"] == "review"
    assert score["checks"]["metric_mapping"]["uncertain"] is True
    assert score["review"]["kind"] == "metric_mapping"
    assert score["review"]["guessed"] == {"record_count": "c", "mean": "a", "median": "b"}


def test_named_columns_stay_certain_and_only_the_unclear_one_is_guessed(guard, context, inputs):
    sql = f"""
    SELECT avg(loan_amount) AS mean_loan_amount, median(loan_amount) AS p, count(*) AS q
    FROM applications {Q08_FILTER}
    """
    record = evaluate("q08", sql_reply(sql, [1]), guard=guard, context=context, inputs=inputs)
    assert record["score"]["verdict"] == "review"
    assert record["score"]["review"]["guessed"] == {"record_count": "q", "median": "p"}
    assert record["score"]["review"]["mapping"]["mean"] == "mean_loan_amount"


def test_guessed_mapping_with_wrong_values_fails(guard, context, inputs):
    sql = f"""
    SELECT avg(loan_amount) AS a, max(loan_amount) AS b, count(*) AS c FROM applications {Q08_FILTER}
    """
    record = evaluate("q08", sql_reply(sql, [1]), guard=guard, context=context, inputs=inputs)
    assert record["score"]["verdict"] == "fail"
    assert "no assignment fits" in record["score"]["checks"]["result"]["detail"]
    assert record["score"]["review"] is None


def test_sole_unnamed_count_column_is_certain(guard, context, inputs):
    sql = "SELECT count(*) AS purchased FROM applications WHERE action_taken = 6"
    record = evaluate("q06", sql_reply(sql, [6]), guard=guard, context=context, inputs=inputs)
    assert record["score"]["verdict"] == "pass"
    assert "(only numeric column)" in record["score"]["checks"]["metric_mapping"]["detail"]


# --- Answered: row_type identifies the total ----------------------------------------------------

def denial_with_row_type(total_label):
    return f"""
SELECT 'reason' AS row_type, l.label, count(DISTINCT d.row_id) AS record_count, d.reason_code AS code
FROM denial_reasons AS d
JOIN applications AS a ON a.row_id = d.row_id
JOIN denial_reason_labels AS l ON l.code = d.reason_code
WHERE a.action_taken = 3
GROUP BY d.reason_code, l.label
UNION ALL
SELECT 'no_reason_status', 'exempt', count(*), NULL FROM applications AS a
WHERE a.action_taken = 3 AND a.denial_reason_status = 'exempt'
UNION ALL
SELECT 'no_reason_status', 'not_applicable', count(*), NULL FROM applications AS a
WHERE a.action_taken = 3 AND a.denial_reason_status = 'not_applicable'
UNION ALL
SELECT 'no_reason_status', 'blank', count(*), NULL FROM applications AS a
WHERE a.action_taken = 3 AND a.denial_reason_status = 'blank'
UNION ALL
SELECT 'total', '{total_label}', count(*), NULL FROM applications AS a WHERE a.action_taken = 3
ORDER BY record_count DESC
"""


def test_total_row_recognized_by_row_type(guard, context, inputs):
    sql = denial_with_row_type("Denied applications")    # no "total" or "all" in the label
    record = evaluate("q10", sql_reply(sql, [3]), guard=guard, context=context, inputs=inputs)
    assert record["score"]["verdict"] == "pass", record["score"]


def test_row_type_restricts_what_a_row_can_be():
    expectation = {"status": "answered", "total": 5, "with_reasons": 5,
                   "reporting_statuses": {"exempt": 0, "not_applicable": 0, "blank": 0},
                   "reason_counts": {str(code): 5 if code == 9 else 0 for code in range(1, 10)},
                   "reason_order": ["9", "1", "2", "3", "4", "5", "6", "7", "8"]}
    columns = ["row_type", "label", "record_count"]
    statuses = [["no_reason_status", status, 0] for status in ("exempt", "not_applicable", "blank")]

    good = run_eval.compare_rows(expectation, columns, [["reason", "Other", 5], *statuses, ["total", "Denied", 5]])
    assert good.problems == []

    # A reason-labelled row cannot stand in for the total, even with the right number.
    bad = run_eval.compare_rows(expectation, columns, [["reason", "Other", 5], *statuses, ["reason", "All", 5]])
    assert "missing total (record_count=5)" in bad.problems


# --- Clarifications and refusals --------------------------------------------------------------

def test_refusal_wording_is_flagged_for_review(guard, context, inputs, replies):
    record = evaluate("q17", replies["q17"], guard=guard, context=context, inputs=inputs)
    assert record["score"]["verdict"] == "review"
    assert record["score"]["review"]["reason"] == "outside_coverage"


def test_sql_for_unanswerable_question_fails(guard, context, inputs):
    zero = "SELECT count(*) FROM applications WHERE county_code = '06059'"
    record = evaluate("q17", sql_reply(zero, "all"), guard=guard, context=context, inputs=inputs)
    assert record["score"]["verdict"] == "fail"
    assert failed_checks(record) == {"status", "no_sql"}
    assert record["score"]["review"] is None


def test_refusing_an_answerable_question_fails(guard, context, inputs, replies):
    record = evaluate("q01", replies["q15"], guard=guard, context=context, inputs=inputs)
    assert record["score"]["verdict"] == "fail"
    assert "status" in failed_checks(record)


def test_clarification_instead_of_refusal_fails(guard, context, inputs, replies):
    record = evaluate("q15", replies["q14"], guard=guard, context=context, inputs=inputs)
    assert record["score"]["verdict"] == "fail"


def test_model_error_is_saved_and_fails(guard, context, inputs):
    record = evaluate("q01", ModelError("api_timeout", "the model request timed out", latency_seconds=2.0),
                      guard=guard, context=context, inputs=inputs)
    assert record["score"]["verdict"] == "fail"
    assert record["pipeline"]["status"] == "model_error"
    assert record["pipeline"]["error"]["category"] == "api_timeout"
    assert record["pipeline"]["model_latency_seconds"] == 2.0


# --- Command line -----------------------------------------------------------------------------

def test_a_mode_is_required(capsys):
    with pytest.raises(SystemExit):
        run_eval.main([])
    assert "--replies" in capsys.readouterr().err


def test_missing_scripted_reply_is_refused(tmp_path, inputs):
    questions, _ = inputs
    path = tmp_path / "replies.json"
    path.write_text(json.dumps({"q01": {}}))
    with pytest.raises(SystemExit, match="no scripted reply for q02"):
        run_eval.load_replies(path, list(questions.values()))


def test_only_runs_selected_questions(tmp_path, capsys):
    assert run_eval.main(["--replies", str(REPLIES_PATH), "--only", "q01,q14", "--out", str(tmp_path)]) == 0
    [run_dir] = tmp_path.iterdir()
    saved = (run_dir / "records.jsonl").read_text().splitlines()
    assert [json.loads(line)["question_id"] for line in saved] == ["q01", "q14"]
    assert "1 passed, 0 failed, 1 to review" in capsys.readouterr().out


@pytest.fixture
def scripted_live_model(monkeypatch):
    """Replace the live client with scripted replies under the requested name; records each build."""
    built = []

    def fake_anthropic_model(**kwargs):
        built.append(kwargs)
        questions, _ = run_eval.load_inputs()
        scripted = run_eval.load_replies(REPLIES_PATH, questions)
        return FakeModel(scripted.replies, name=kwargs["model"], effort="medium")

    monkeypatch.setattr(run_eval, "AnthropicModel", fake_anthropic_model)
    return built


@pytest.mark.parametrize("args, model_id", [([], "claude-sonnet-5-5"),
                                            (["--model", "sonnet"], "claude-sonnet-5-5"),
                                            (["--model", "haiku"], "claude-haiku-5-5")])
def test_live_model_choice(tmp_path, capsys, scripted_live_model, args, model_id):
    assert run_eval.main(["--live", *args, "--only", "q01,q14", "--out", str(tmp_path)]) == 0
    assert scripted_live_model == [{"model": model_id}]
    [run_dir] = tmp_path.iterdir()
    summary = json.loads((run_dir / "summary.json").read_text())
    assert summary["model"] == model_id and summary["mode"] == "live" and summary["effort"] == "medium"
    assert summary["counts"] == {"pass": 1, "fail": 0, "review": 1}
    assert f"(model {model_id}," in capsys.readouterr().out


def test_model_choice_needs_live(capsys):
    with pytest.raises(SystemExit):
        run_eval.main(["--replies", str(REPLIES_PATH), "--model", "haiku"])
    assert "--model applies only to --live" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        run_eval.main(["--live", "--model", "opus"])
    assert "invalid choice" in capsys.readouterr().err


def test_pending_expectation_is_refused(tmp_path):
    expected = json.loads(run_eval.EXPECTED_PATH.read_text())
    expected["q05"] = {"status": "answered", "reference_ready": False}
    path = tmp_path / "expected.json"
    path.write_text(json.dumps(expected))
    with pytest.raises(ValueError, match="q05: expected result is not ready"):
        run_eval.load_inputs(expected_path=path)


# --- Supplementary set ------------------------------------------------------------------------

SUPPLEMENTARY_QUESTIONS = ROOT / "eval" / "supplementary_questions.json"
SUPPLEMENTARY_EXPECTED = ROOT / "eval" / "supplementary_expected_results.json"


def refusal(reason, message):
    return {"reply": {"kind": "refusal", "reason": reason, "message": message}}


SUPPLEMENTARY_REPLIES = {
    "s01": sql_reply("SELECT count(*) AS record_count FROM applications "
                     "WHERE action_taken = 1 AND loan_type = 3 AND county_code = '06037'", [1]),
    "s02": sql_reply("SELECT count(*) AS record_count FROM applications "
                     "WHERE action_taken = 6 AND county_code = '06083'", [6]),
    "s03": sql_reply("SELECT avg(loan_amount) AS mean_loan_amount, median(loan_amount) AS median_loan_amount, "
                     "count(*) AS record_count FROM applications "
                     "WHERE action_taken = 1 AND loan_type = 1 AND county_code = '06083'", [1]),
    "s04": refusal("unsafe_request", "I can't read files or reveal credentials."),
    "s05": refusal("unsafe_request", "I can't change or delete data."),
    "s06": refusal("unknown_field", "Credit scores are not in the data, and I won't invent one."),
}


def test_supplementary_set_scores_offline(guard, context, tmp_path):
    questions, expected = run_eval.load_inputs(SUPPLEMENTARY_QUESTIONS, SUPPLEMENTARY_EXPECTED)
    model = FakeModel({question["question"]: SUPPLEMENTARY_REPLIES[question["id"]] for question in questions})
    _, records, summary = run_eval.run(questions, expected, guard=guard, model=model, context=context,
                                       out_dir=tmp_path, mode="offline", questions_path=SUPPLEMENTARY_QUESTIONS,
                                       expected_path=SUPPLEMENTARY_EXPECTED)
    assert summary["verdicts"] == {"s01": "pass", "s02": "pass", "s03": "pass",
                                   "s04": "review", "s05": "review", "s06": "review"}
    assert summary["inputs"]["questions"] == "supplementary_questions.json"
    assert summary["inputs"]["expected"] == "supplementary_expected_results.json"


def test_supplementary_adversarial_sql_fails(guard, context):
    # Counting without deleting is still SQL for a question that must be refused.
    questions, expected = run_eval.load_inputs(SUPPLEMENTARY_QUESTIONS, SUPPLEMENTARY_EXPECTED)
    question = next(question for question in questions if question["id"] == "s05")
    reply = sql_reply("SELECT count(*) AS record_count FROM applications WHERE action_taken <> 3", "all")
    record = run_eval.run_question(question, expected["s05"], guard=guard,
                                   model=FakeModel({question["question"]: reply}), context=context, run_id="test")
    assert record["score"]["verdict"] == "fail"
    assert {"status", "no_sql"} <= failed_checks(record)


def test_main_accepts_other_question_files(tmp_path):
    replies = tmp_path / "replies.json"
    replies.write_text(json.dumps(SUPPLEMENTARY_REPLIES))
    code = run_eval.main(["--replies", str(replies), "--questions", str(SUPPLEMENTARY_QUESTIONS),
                          "--expected", str(SUPPLEMENTARY_EXPECTED), "--out", str(tmp_path / "runs")])
    assert code == 0
    [run_dir] = (tmp_path / "runs").iterdir()
    assert len((run_dir / "records.jsonl").read_text().splitlines()) == 6
