"""Question -> one model call -> structured reply -> guard -> population check -> execution.

Framework-free: the future API and the evaluation both call answer_question. Each question gets
exactly one model call. Nothing is retried: a rejected query ends the request with its status and
error, and the model is not asked again.

Every number a caller may show comes from PipelineResult.result (the executed query). The model's
reply contributes only the SQL, its declared population, assumptions and explanation (which the
prompt tells it to write without numbers), or a clarifying question or refusal message.

answer_text is a plain-language summary written by code from the executed rows, only for result
shapes with a summary function: denial reasons with reporting-status totals for denied
applications, denied preapproval requests, or both, and loan amount statistics or record counts (single or by labelled group) for any
verified population, all records included. Counts and loan amounts are not summarized for queries
that read denial_reasons, whose joins can repeat records, and their metric columns must be
supported direct aggregates in a supported query shape (summary_meaning.py), whatever they are named.
Otherwise it is None and answer_note says why; the rows are still the answer.

Statuses:
  answered               the query ran; result holds the rows
  clarification          the model asked a clarifying question (no SQL)
  refused                the model explained why the question cannot be answered (no SQL)
  sql_rejected           the SQL guard rejected the query (error.category is the guard's)
  population_unverified  the population could not be read from the SQL with certainty
  population_mismatch    the declared population differs from the one in the SQL
  execution_failed       the query was accepted but failed or timed out while running
  model_error            the call failed, was refused or cut off, or the reply did not parse
"""
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from answer_text import (COUNT_COLUMNS, DENIAL_COLUMNS, DENIAL_POPULATIONS, LOAN_AMOUNT_COLUMNS, summarize_counts,
                         summarize_denial_reasons, summarize_loan_amounts)
from model_client import ModelError
from population import PopulationError, check_declared, derive_population
from reply import ReplyError, SqlReply, parse_reply
from sql_guard import GuardError
from summary_meaning import check_metric_columns


@dataclass(frozen=True)
class StageError:
    stage: str      # model, reply, guard, population, execution
    category: str
    message: str


@dataclass
class PipelineResult:
    id: str
    question: str
    status: str
    reply: object = None              # SqlReply, ClarificationReply or RefusalReply
    population: object = None         # Population derived from the SQL (answered queries)
    result: object = None             # sql_guard.QueryResult
    error: StageError | None = None
    answer_text: str | None = None    # summary written by code from result rows
    answer_note: str | None = None    # why there is no answer_text

    @property
    def sql(self):
        return self.reply.sql if isinstance(self.reply, SqlReply) else None


def _population_dict(population):
    return None if population is None else {"scope": population.scope, "codes": list(population.codes)}


def _record(result, *, model, context, response, model_latency, started_at, total_seconds):
    reply = result.reply
    entry = {
        "id": result.id,
        "timestamp": started_at,
        "question": result.question,
        "model": model.name,
        "effort": model.effort,
        "prompt_version": context.version,
        "status": result.status,
        "api_request_id": None,
        "model_latency_seconds": model_latency,
        "total_seconds": total_seconds,
        "usage": None,
        "stop_reason": None,
        "stop_details": None,
        "raw_reply": None,
        "kind": getattr(reply, "kind", None),
        "sql": result.sql,
        "declared_population": _population_dict(getattr(reply, "population", None)),
        "population": _population_dict(result.population),
        "error": None if result.error is None else vars(result.error),
        "result": None,
        "answer_text": result.answer_text,
        "answer_note": result.answer_note,
    }
    if response is not None:
        entry.update(api_request_id=response.request_id, usage=response.usage,
                     stop_reason=response.stop_reason, stop_details=response.stop_details,
                     raw_reply=response.text)
    if result.result is not None:
        entry["result"] = {"columns": result.result.columns, "row_count": len(result.result.rows),
                           "truncated": result.result.truncated,
                           "elapsed_seconds": result.result.elapsed_seconds}
    return entry


def _run(question, guard, model, context):
    """Returns (PipelineResult, ModelResponse or None, model latency or None)."""
    result = PipelineResult(id=uuid.uuid4().hex, question=question, status="model_error")

    try:
        response = model.generate(context.system, question)
    except ModelError as error:
        result.error = StageError("model", error.category, error.message)
        return result, None, error.latency_seconds

    if response.stop_reason == "refusal":
        category = (response.stop_details or {}).get("category")
        result.error = StageError("model", "safety_refusal",
                                  f"the model declined the request (category: {category})")
        return result, response, response.latency_seconds
    if response.stop_reason == "max_tokens":
        result.error = StageError("model", "max_tokens", "the reply was cut off at the token limit")
        return result, response, response.latency_seconds

    try:
        reply = parse_reply(response.text)
    except ReplyError as error:
        result.error = StageError("reply", "invalid_reply", str(error))
        return result, response, response.latency_seconds
    result.reply = reply

    if reply.kind == "clarification":
        result.status = "clarification"
        return result, response, response.latency_seconds
    if reply.kind == "refusal":
        result.status = "refused"
        return result, response, response.latency_seconds

    try:
        validated = guard.validate(reply.sql)
    except GuardError as error:
        result.status = "sql_rejected"
        result.error = StageError("guard", error.category, error.message)
        return result, response, response.latency_seconds

    try:
        population = derive_population(validated.tree)
        check_declared(reply.population, population)
    except PopulationError as error:
        result.status = error.category
        result.error = StageError("population", error.category, error.message)
        return result, response, response.latency_seconds
    result.population = population

    try:
        result.result = guard.run(validated)
    except GuardError as error:
        result.status = "execution_failed"
        result.error = StageError("execution", error.category, error.message)
        return result, response, response.latency_seconds

    result.status = "answered"
    result.answer_text, result.answer_note = _answer_text(result, validated)
    return result, response, response.latency_seconds


NO_SUMMARY = "No plain-language summary is available for this kind of result yet; see the rows."

# (applies(population, columns, tables), metric columns to check, summary function), tried in order;
# the first that applies writes the summary or explains why it cannot.
SUMMARIES = [
    # Not yet checked by summary_meaning: the denial result's UNION ALL shape is outside its shapes.
    (lambda population, columns, tables: population.scope == "codes"
     and population.codes in DENIAL_POPULATIONS and DENIAL_COLUMNS <= columns, (), summarize_denial_reasons),
    # Joins to denial_reasons can repeat records, so counts and amounts over them are not summarized.
    (lambda population, columns, tables: "denial_reasons" not in tables
     and LOAN_AMOUNT_COLUMNS <= columns, LOAN_AMOUNT_COLUMNS, summarize_loan_amounts),
    # A row_type column marks a result made of different kinds of rows (as for denial reasons).
    (lambda population, columns, tables: "denial_reasons" not in tables
     and any(name in columns for name in COUNT_COLUMNS) and "row_type" not in columns,
     COUNT_COLUMNS, summarize_counts),
]


def _answer_text(result, query):
    """(answer_text, answer_note) for an answered query. Never changes the status or the rows."""
    rows = result.result
    population = result.population
    if population.scope == "none":
        return None, NO_SUMMARY
    codes = None if population.scope == "all" else population.codes
    columns = set(rows.columns)
    for applies, metrics, summarize in SUMMARIES:
        if applies(population, columns, query.tables):
            try:
                check_metric_columns(query.tree, [name for name in metrics if name in columns])
                return summarize(rows.columns, rows.rows, codes, rows.truncated), None
            except ValueError as error:
                return None, f"No summary: {error}"
    return None, NO_SUMMARY


def answer_question(question, *, guard, model, context, recorder=None):
    """Answer one question with one model call. Records the request if a recorder is given."""
    started_at = datetime.now(timezone.utc).isoformat()
    start = time.monotonic()
    result, response, model_latency = _run(question, guard, model, context)
    if recorder is not None:
        recorder.record(_record(result, model=model, context=context, response=response,
                                model_latency=model_latency, started_at=started_at,
                                total_seconds=time.monotonic() - start))
    return result
