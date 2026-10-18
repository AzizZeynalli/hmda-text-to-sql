"""Question -> one model call -> structured reply -> guard -> population check -> execution.

Framework-free: the future API and the evaluation both call answer_question. Each question gets
exactly one model call. Nothing is retried: a rejected query ends the request with its status and
error, and the model is not asked again.

Every number a caller may show comes from PipelineResult.result (the executed query). The model's
reply contributes only the SQL, its declared population, assumptions and explanation (which the
prompt tells it to write without numbers), or a clarifying question or refusal message.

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

from model_client import ModelError
from population import PopulationError, check_declared, derive_population
from reply import ReplyError, SqlReply, parse_reply
from sql_guard import GuardError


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
    return result, response, response.latency_seconds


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
