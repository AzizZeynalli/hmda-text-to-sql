"""Start the API server with the live model (each question is one paid API call, no retries).

Usage: .venv/bin/python scripts/serve.py [--host 127.0.0.1] [--port 8000] [--max-concurrent-requests N]

Builds the same pieces as scripts/ask.py: the SQL guard over data/hmda.duckdb, the prompt context,
the Anthropic model (key from .env) and the request log in data/logs/requests.jsonl. Startup
fails, before any request is accepted, if the database or the API key is missing.

The concurrency limit defaults to HMDA_MAX_CONCURRENT_REQUESTS, or 2 when that is not set.
The server listens on 127.0.0.1 by default: anyone who can reach it can spend the API key.
"""
import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from api import DEFAULT_MAX_CONCURRENT_REQUESTS, create_app  # noqa: E402
from model_client import AnthropicModel, ModelError  # noqa: E402
from prompt import build_prompt_context  # noqa: E402
from request_log import JsonlRecorder  # noqa: E402
from sql_guard import GuardError, SqlGuard  # noqa: E402

DB_PATH = ROOT / "data" / "hmda.duckdb"
LIMIT_ENV = "HMDA_MAX_CONCURRENT_REQUESTS"


class StartupError(Exception):
    pass


def default_limit(environ=os.environ):
    value = environ.get(LIMIT_ENV)
    if value is None or not value.strip():
        return DEFAULT_MAX_CONCURRENT_REQUESTS
    try:
        limit = int(value)
    except ValueError:
        raise StartupError(f"{LIMIT_ENV} must be a whole number, got {value!r}")
    if limit < 1:
        raise StartupError(f"{LIMIT_ENV} must be at least 1, got {limit}")
    return limit


def build_app(max_concurrent_requests, *, db_path=DB_PATH, model=None, recorder=None):
    """The app with its dependencies. model and recorder default to the live model and JSONL log."""
    if not Path(db_path).is_file():
        raise StartupError(f"no database at {db_path}; run scripts/build_db.py first")
    try:
        guard = SqlGuard(db_path)
    except GuardError as error:
        raise StartupError(f"{error.category}: {error.message}")
    context = build_prompt_context(guard.schema)
    if model is None:
        try:
            model = AnthropicModel()
        except ModelError as error:
            raise StartupError(f"{error.category}: {error.message}")
    return create_app(guard=guard, model=model, context=context,
                      recorder=recorder if recorder is not None else JsonlRecorder(),
                      max_concurrent_requests=max_concurrent_requests)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--max-concurrent-requests", type=int,
                        help=f"questions processed at once (default: ${LIMIT_ENV} or "
                             f"{DEFAULT_MAX_CONCURRENT_REQUESTS})")
    args = parser.parse_args()

    try:
        limit = args.max_concurrent_requests
        if limit is None:
            limit = default_limit()
        elif limit < 1:
            raise StartupError(f"--max-concurrent-requests must be at least 1, got {limit}")
        app = build_app(limit)
    except StartupError as error:
        print(f"Startup failed: {error}", file=sys.stderr)
        return 1

    import uvicorn

    print(f"Max concurrent requests: {limit}", flush=True)
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
