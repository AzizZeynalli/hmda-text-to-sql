"""HTTP layer over the pipeline: one POST /api/ask per question, plus a health check.

Only transport concerns live here: input validation, the concurrency limit and turning a
PipelineResult into JSON. Statuses, population rules, summaries and error categories all come
from the pipeline unchanged.

Every pipeline outcome (answered, clarification, refused, sql_rejected, model_error, ...) is
returned with HTTP 200 and its status in the body, because the UI shows each of them. Other codes:
422 for an invalid question, 503 when the concurrency limit is reached, 500 for unexpected errors.

The concurrency limit counts whole requests (the model call and the query), so it caps both
parallel API spend and parallel DuckDB queries, which share one database instance's memory and
thread settings. A request over the limit is rejected at once rather than queued.

When given a built frontend directory (frontend/dist), the app also serves it at /, so one
server handles both the UI and the API. Unknown /api/... paths get a JSON 404 rather than falling
through to the static files.

Startup wiring (database, prompt, live model, request log, frontend directory) is in
scripts/serve.py.
"""
import math
import threading
from decimal import Decimal
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, HTTPException
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, StringConstraints

from pipeline import answer_question

MAX_QUESTION_LENGTH = 2000
DEFAULT_MAX_CONCURRENT_REQUESTS = 2
BUSY_RETRY_AFTER_SECONDS = 5

Question = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1,
                                            max_length=MAX_QUESTION_LENGTH)]


class AskRequest(BaseModel):
    question: Question


class PopulationOut(BaseModel):
    scope: str
    codes: list[int]


class ClarificationOut(BaseModel):
    question: str
    options: list[str]


class RefusalOut(BaseModel):
    reason: str
    message: str


class ErrorOut(BaseModel):
    stage: str
    category: str
    message: str


class AskResponse(BaseModel):
    id: str
    status: str
    answer_text: str | None
    answer_note: str | None
    sql: str | None
    explanation: str | None
    assumptions: list[str]
    declared_population: PopulationOut | None
    population: PopulationOut | None
    columns: list[str]
    rows: list[list]
    truncated: bool
    row_limit: int | None
    clarification: ClarificationOut | None
    refusal: RefusalOut | None
    error: ErrorOut | None


def _json_value(value):
    """One result cell as a JSON-safe value.

    NaN and infinities (e.g. from 0.0/0.0) are not valid JSON, so they are sent as strings.
    Decimals (e.g. from SUM or ROUND over DECIMAL) would be sent as strings by Pydantic; they are
    sent as numbers instead, as FastAPI's own encoder does: int when whole, otherwise float.
    """
    if isinstance(value, Decimal):
        if not value.is_finite():
            return "NaN" if value.is_nan() else ("Infinity" if value > 0 else "-Infinity")
        value = int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, float) and not math.isfinite(value):
        return "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")
    return value


def _population(population):
    return None if population is None else PopulationOut(scope=population.scope, codes=list(population.codes))


def to_response(result):
    reply = result.reply
    kind = getattr(reply, "kind", None)
    rows = result.result
    error = result.error
    return AskResponse(
        id=result.id,
        status=result.status,
        answer_text=result.answer_text,
        answer_note=result.answer_note,
        sql=result.sql,
        explanation=reply.explanation if kind == "sql" else None,
        assumptions=list(reply.assumptions) if kind == "sql" else [],
        declared_population=_population(reply.population) if kind == "sql" else None,
        population=_population(result.population),
        columns=rows.columns if rows is not None else [],
        rows=[[_json_value(v) for v in row] for row in rows.rows] if rows is not None else [],
        truncated=rows.truncated if rows is not None else False,
        row_limit=rows.row_limit if rows is not None else None,
        clarification=(ClarificationOut(question=reply.question, options=list(reply.options))
                       if kind == "clarification" else None),
        refusal=RefusalOut(reason=reply.reason, message=reply.message) if kind == "refusal" else None,
        error=None if error is None else ErrorOut(stage=error.stage, category=error.category,
                                                  message=error.message),
    )


def has_frontend_build(frontend_dir):
    return (Path(frontend_dir) / "index.html").is_file()


def _serve_frontend(app, frontend_dir):
    if not has_frontend_build(frontend_dir):
        raise ValueError(f"no frontend build at {frontend_dir}; run npm run build in frontend/")

    # Registered after the real API routes, so it only sees requests they did not take: unknown
    # /api/... paths (404), and known paths with the wrong method. Those would otherwise become
    # 404 too, because this route matches them fully; they keep their 405 and Allow header.
    allowed = {route.path: route.methods for route in app.routes if isinstance(route, APIRoute)}

    @app.api_route("/api/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
                   include_in_schema=False)
    def unknown_api(path: str):
        methods = allowed.get(f"/api/{path}")
        if methods:
            raise HTTPException(status_code=405, detail="Method Not Allowed",
                                headers={"Allow": ", ".join(sorted(methods))})
        raise HTTPException(status_code=404, detail="Not found")

    app.mount("/", StaticFiles(directory=frontend_dir, html=True), name="frontend")


def create_app(*, guard, model, context, recorder=None,
               max_concurrent_requests=DEFAULT_MAX_CONCURRENT_REQUESTS, frontend_dir=None):
    """The API app. With frontend_dir (a built frontend/dist), it also serves the UI at /."""
    if max_concurrent_requests < 1:
        raise ValueError("max_concurrent_requests must be at least 1")
    slots = threading.BoundedSemaphore(max_concurrent_requests)

    app = FastAPI(title="HMDA Text-to-SQL")

    @app.get("/api/health")
    def health():
        # No model call and no query: safe to poll.
        return {"status": "ok", "model": model.name, "prompt_version": context.version,
                "max_concurrent_requests": max_concurrent_requests}

    # A plain def runs in FastAPI's thread pool, so the blocking model call and query do not
    # stall the event loop.
    @app.post("/api/ask", response_model=AskResponse)
    def ask(request: AskRequest):
        if not slots.acquire(blocking=False):
            raise HTTPException(
                status_code=503,
                detail="The server is busy with other questions. Please try again shortly.",
                headers={"Retry-After": str(BUSY_RETRY_AFTER_SECONDS)},
            )
        try:
            result = answer_question(request.question, guard=guard, model=model,
                                     context=context, recorder=recorder)
        finally:
            slots.release()
        return to_response(result)

    if frontend_dir is not None:
        _serve_frontend(app, Path(frontend_dir))

    return app
