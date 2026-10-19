"""Tests for backend/api.py and scripts/serve.py, offline with FakeModel (no API key, no API calls).

Need data/hmda.duckdb (scripts/build_db.py).
"""
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import compare_sql_to_reference as baseline
import serve
from api import MAX_QUESTION_LENGTH, create_app
from model_client import FakeModel, ModelError
from prompt import build_prompt_context
from request_log import JsonlRecorder, MemoryRecorder
from sql_guard import SqlGuard

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "hmda.duckdb"

pytestmark = pytest.mark.skipif(not DB_PATH.exists(), reason="run scripts/build_db.py first")

QUESTION = "What is the average loan amount by loan type?"
WAIT_SECONDS = 10  # upper bound for thread hand-offs; the tests never sleep


@pytest.fixture(scope="module")
def guard():
    return SqlGuard(DB_PATH)


@pytest.fixture(scope="module")
def context(guard):
    return build_prompt_context(guard.schema)


def sql_reply(sql, codes=(1,)):
    return {"reply": {"kind": "sql", "sql": sql,
                      "population": {"scope": "codes", "action_taken": list(codes)},
                      "assumptions": ["Only originated loans (action_taken = 1)."],
                      "explanation": "Average and median loan amount for each loan type."}}


def make_client(guard, context, model, recorder=None, **kwargs):
    app = create_app(guard=guard, model=model, context=context, recorder=recorder, **kwargs)
    return TestClient(app, raise_server_exceptions=False)


def post(client, question=QUESTION):
    return client.post("/api/ask", json={"question": question})


class BlockingModel:
    """Fake model that holds its slot until released, so overlapping requests are deterministic."""

    name = "blocking-fake-model"
    effort = None

    def __init__(self, reply):
        self.inner = FakeModel({}, name=self.name)
        self.reply = reply
        self.entered = threading.Semaphore(0)
        self.release = threading.Event()

    @property
    def calls(self):
        return self.inner.calls

    def generate(self, system, question):
        self.inner.replies[question] = self.reply
        self.entered.release()
        assert self.release.wait(WAIT_SECONDS), "test never released the model"
        return self.inner.generate(system, question)


REFUSAL = {"reply": {"kind": "refusal", "reason": "outside_coverage",
                     "message": "The data covers only 2024 in two California counties."}}


# --- Responses for each pipeline outcome ---------------------------------------------------

# Column names match the loan-amount summary (same SQL as tests/test_pipeline.py).
LOAN_SUMMARY_SQL = """
SELECT lt.label AS loan_type, a.loan_type AS loan_type_code, AVG(a.loan_amount) AS mean_loan_amount,
       MEDIAN(a.loan_amount) AS median_loan_amount, COUNT(*) AS record_count
FROM applications a JOIN loan_type_labels lt ON lt.code = a.loan_type
WHERE a.action_taken = 1 GROUP BY lt.label, a.loan_type ORDER BY a.loan_type
"""


def test_answered_question_returns_rows_sql_and_assumptions(guard, context):
    model = FakeModel({QUESTION: sql_reply(LOAN_SUMMARY_SQL)})
    recorder = MemoryRecorder()
    response = post(make_client(guard, context, model, recorder))

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "answered" and body["error"] is None
    assert body["sql"] == LOAN_SUMMARY_SQL
    assert body["explanation"] == "Average and median loan amount for each loan type."
    assert body["assumptions"] == ["Only originated loans (action_taken = 1)."]
    assert body["declared_population"] == body["population"] == {"scope": "codes", "codes": [1]}
    assert body["answer_text"].startswith("Record scope: originated loans") and body["answer_note"] is None
    assert body["truncated"] is False and body["row_limit"] == guard.limits.max_rows
    assert body["clarification"] is None and body["refusal"] is None

    # The rows are the executed result, unchanged.
    expected = guard.validate_and_run(LOAN_SUMMARY_SQL)
    assert body["columns"] == expected.columns
    assert body["rows"] == [list(row) for row in expected.rows]

    assert len(model.calls) == 1
    assert [entry["id"] for entry in recorder.entries] == [body["id"]]


def test_answered_without_summary_passes_the_note_through(guard, context):
    body = post(make_client(guard, context, FakeModel({QUESTION: sql_reply(baseline.AVERAGE_LOAN_AMOUNT_SQL)}))).json()
    assert body["status"] == "answered"
    assert body["answer_text"] is None
    assert "No plain-language summary" in body["answer_note"]
    assert len(body["rows"]) == 4


def test_clarification(guard, context):
    reply = {"reply": {"kind": "clarification", "question": "Which loan amount statistic?",
                       "options": ["Average", "Median"]}}
    body = post(make_client(guard, context, FakeModel({QUESTION: reply}))).json()
    assert body["status"] == "clarification"
    assert body["clarification"] == {"question": "Which loan amount statistic?", "options": ["Average", "Median"]}
    assert body["sql"] is None and body["rows"] == [] and body["columns"] == []
    assert body["assumptions"] == [] and body["explanation"] is None and body["row_limit"] is None


def test_refusal(guard, context):
    body = post(make_client(guard, context, FakeModel({QUESTION: REFUSAL}))).json()
    assert body["status"] == "refused"
    assert body["refusal"] == {"reason": "outside_coverage", "message": REFUSAL["reply"]["message"]}
    assert body["sql"] is None and body["clarification"] is None


def test_rejected_sql_is_reported_not_run(guard, context):
    body = post(make_client(guard, context, FakeModel({QUESTION: sql_reply("DROP TABLE applications")}))).json()
    assert body["status"] == "sql_rejected"
    assert body["error"]["stage"] == "guard" and body["error"]["category"] == "not_select"
    assert body["sql"] == "DROP TABLE applications"
    assert body["rows"] == [] and body["population"] is None


def test_model_error_is_a_200_with_status(guard, context):
    model = FakeModel({QUESTION: ModelError("api_timeout", "the model request timed out")})
    response = post(make_client(guard, context, model))
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "model_error"
    assert body["error"] == {"stage": "model", "category": "api_timeout",
                             "message": "the model request timed out"}


def test_numbers_are_json_safe(guard, context):
    sql = ("SELECT 0.0 / 0.0 AS not_a_number, TRY_CAST('inf' AS DOUBLE) AS high, "
           "TRY_CAST('-inf' AS DOUBLE) AS low, 1.5 AS normal, "
           "CAST(2.25 AS DECIMAL(10, 2)) AS fraction, CAST(7 AS DECIMAL(10, 2)) AS whole")
    reply = sql_reply(sql)
    reply["reply"]["population"] = {"scope": "none", "action_taken": []}
    response = post(make_client(guard, context, FakeModel({QUESTION: reply})))
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "answered"
    # Decimals stay JSON numbers (Pydantic would otherwise send them as strings).
    assert body["rows"] == [["NaN", "Infinity", "-Infinity", 1.5, 2.25, 7]]


# --- Input validation ----------------------------------------------------------------------

@pytest.mark.parametrize("payload", [
    {"question": ""},
    {"question": "   \n\t "},
    {"question": "x" * (MAX_QUESTION_LENGTH + 1)},
    {"question": 42},
    {},
])
def test_invalid_questions_are_rejected_before_the_model(guard, context, payload):
    model = FakeModel({})
    response = make_client(guard, context, model).post("/api/ask", json=payload)
    assert response.status_code == 422
    assert isinstance(response.json()["detail"], list)  # one error format for every case
    assert model.calls == []


def test_question_is_trimmed_before_the_model_sees_it(guard, context):
    model = FakeModel({QUESTION: REFUSAL})
    assert post(make_client(guard, context, model), f"  {QUESTION}\n").json()["status"] == "refused"
    assert model.calls == [(context.system, QUESTION)]


def test_health_makes_no_model_call(guard, context):
    model = FakeModel({})
    response = make_client(guard, context, model, max_concurrent_requests=3).get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "model": "fake-model", "prompt_version": context.version,
                               "max_concurrent_requests": 3}
    assert model.calls == []


# --- Concurrency limit ---------------------------------------------------------------------

def test_request_over_the_limit_gets_503_without_a_model_call(guard, context):
    model = BlockingModel(REFUSAL)
    with make_client(guard, context, model, max_concurrent_requests=1) as client, \
            ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(post, client)
        assert model.entered.acquire(timeout=WAIT_SECONDS)

        busy = post(client)
        assert busy.status_code == 503
        assert busy.headers["Retry-After"] == "5"
        assert "busy" in busy.json()["detail"]
        assert len(model.calls) == 0  # the held request has not finished; the rejected one never called

        model.release.set()
        assert first.result(timeout=WAIT_SECONDS).json()["status"] == "refused"
        assert post(client).json()["status"] == "refused"  # slot freed again
    assert len(model.calls) == 2


def test_requests_up_to_the_limit_run_together(guard, context):
    model = BlockingModel(REFUSAL)
    with make_client(guard, context, model, max_concurrent_requests=2) as client, \
            ThreadPoolExecutor(max_workers=2) as pool:
        held = [pool.submit(post, client) for _ in range(2)]
        for _ in held:
            assert model.entered.acquire(timeout=WAIT_SECONDS)  # both inside the model at once
        assert post(client).status_code == 503
        model.release.set()
        assert [f.result(timeout=WAIT_SECONDS).status_code for f in held] == [200, 200]


def test_slot_is_released_after_an_unexpected_error(guard, context):
    model = FakeModel({QUESTION: RuntimeError("bug in a model client")})
    client = make_client(guard, context, model, max_concurrent_requests=1)
    assert post(client).status_code == 500
    model.replies[QUESTION] = REFUSAL
    assert post(client).status_code == 200


def test_limit_must_be_positive(guard, context):
    with pytest.raises(ValueError):
        create_app(guard=guard, model=FakeModel({}), context=context, max_concurrent_requests=0)


def test_jsonl_recorder_keeps_concurrent_lines_whole(tmp_path):
    recorder = JsonlRecorder(tmp_path / "requests.jsonl")
    entries = [{"id": i, "raw_reply": str(i) * 50_000} for i in range(20)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(recorder.record, entries))
    lines = (tmp_path / "requests.jsonl").read_text(encoding="utf-8").splitlines()
    assert sorted(json.loads(line)["id"] for line in lines) == list(range(20))


# --- Startup wiring (scripts/serve.py) -----------------------------------------------------

def test_serve_builds_a_working_app_with_the_existing_setup():
    model = FakeModel({QUESTION: sql_reply(baseline.AVERAGE_LOAN_AMOUNT_SQL)})
    recorder = MemoryRecorder()
    client = TestClient(serve.build_app(1, model=model, recorder=recorder))
    assert client.get("/api/health").json()["max_concurrent_requests"] == 1
    assert post(client).json()["status"] == "answered"
    assert len(recorder.entries) == 1


def test_serve_fails_fast_without_the_database(tmp_path):
    with pytest.raises(serve.StartupError, match="build_db.py"):
        serve.build_app(1, db_path=tmp_path / "missing.duckdb", model=FakeModel({}))


@pytest.mark.parametrize("value, expected", [(None, 2), ("", 2), ("1", 1), (" 4 ", 4)])
def test_limit_from_environment(value, expected):
    environ = {} if value is None else {serve.LIMIT_ENV: value}
    assert serve.default_limit(environ) == expected


@pytest.mark.parametrize("value", ["0", "-1", "two"])
def test_invalid_limit_in_environment(value):
    with pytest.raises(serve.StartupError):
        serve.default_limit({serve.LIMIT_ENV: value})
