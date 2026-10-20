"""Model clients: one call in, the raw reply text and request metadata out.

AnthropicModel calls Claude Sonnet 5.5 once per question with the reply schema as the structured
output format. Retries are off: the SDK's automatic retries are disabled (max_retries=0) and no
refusal fallback to another model is configured, so every request is exactly one model call.

The evaluation can also run Claude Haiku 5.5 (EVAL_MODELS["haiku"]) with exactly the same request:
adaptive thinking, effort medium, the same schema and system prompt, no sampling parameters, no
prefill and no fallback (Haiku 5.5 has no server-side fallback). The app itself stays on Sonnet.

The API key is read only from ANTHROPIC_API_KEY in the repository's .env file and passed straight
to the SDK client. It is never printed, logged or stored on the result.

FakeModel returns scripted replies for offline tests and goes through the same parsing path.
"""
import json
import time
from dataclasses import dataclass, field
from pathlib import Path

from reply import REPLY_SCHEMA

ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT / ".env"

MODEL = "claude-sonnet-5-5"
HAIKU_MODEL = "claude-haiku-5-5"
EVAL_MODELS = {"sonnet": MODEL, "haiku": HAIKU_MODEL}
EFFORT = "medium"
MAX_TOKENS = 16_000
TIMEOUT_SECONDS = 120.0


@dataclass(frozen=True)
class ModelResponse:
    text: str | None
    stop_reason: str | None
    model: str
    request_id: str | None = None
    usage: dict = field(default_factory=dict)
    latency_seconds: float = 0.0
    stop_details: dict | None = None


class ModelError(Exception):
    """The model call failed. category is stable; message is safe to show and log."""

    def __init__(self, category, message, request_id=None, latency_seconds=None):
        super().__init__(f"{category}: {message}")
        self.category = category
        self.message = message
        self.request_id = request_id
        self.latency_seconds = latency_seconds


def read_api_key(env_path=ENV_PATH):
    """ANTHROPIC_API_KEY from the .env file only (not the shell environment)."""
    from dotenv import dotenv_values

    if not Path(env_path).is_file():
        raise ModelError("missing_api_key", "no .env file at the repository root; copy .env.example to .env")
    key = (dotenv_values(env_path).get("ANTHROPIC_API_KEY") or "").strip()
    if not key:
        raise ModelError("missing_api_key", "ANTHROPIC_API_KEY is not set in .env")
    return key


def _usage(usage):
    names = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    return {name: getattr(usage, name, None) for name in names} if usage is not None else {}


class AnthropicModel:
    def __init__(self, model=MODEL, effort=EFFORT, max_tokens=MAX_TOKENS, timeout=TIMEOUT_SECONDS,
                 client=None, env_path=ENV_PATH):
        self.name = model
        self.effort = effort
        self.max_tokens = max_tokens
        if client is None:
            import anthropic

            client = anthropic.Anthropic(api_key=read_api_key(env_path), max_retries=0, timeout=timeout)
        self._client = client

    def generate(self, system, question):
        import anthropic

        start = time.monotonic()
        try:
            response = self._client.messages.create(
                model=self.name,
                max_tokens=self.max_tokens,
                system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                messages=[{"role": "user", "content": question}],
                thinking={"type": "adaptive"},
                output_config={"effort": self.effort,
                               "format": {"type": "json_schema", "schema": REPLY_SCHEMA}},
            )
        except anthropic.APITimeoutError:
            raise ModelError("api_timeout", "the model request timed out",
                             latency_seconds=time.monotonic() - start)
        except anthropic.APIConnectionError:
            raise ModelError("api_connection", "could not connect to the Anthropic API",
                             latency_seconds=time.monotonic() - start)
        except anthropic.APIStatusError as error:
            raise ModelError("api_status", f"HTTP {error.status_code}: {error.message}",
                             request_id=error.request_id, latency_seconds=time.monotonic() - start)

        details = getattr(response, "stop_details", None)
        return ModelResponse(
            text="".join(block.text for block in response.content if block.type == "text") or None,
            stop_reason=response.stop_reason,
            model=response.model,
            request_id=getattr(response, "_request_id", None),
            usage=_usage(response.usage),
            latency_seconds=time.monotonic() - start,
            stop_details=({"category": getattr(details, "category", None),
                           "explanation": getattr(details, "explanation", None)} if details else None),
        )


class FakeModel:
    """Scripted model for offline tests.

    replies maps a question to a reply dict (serialized as JSON), a raw string, a ModelResponse,
    or an exception to raise. calls records every (system, question) received.
    """

    def __init__(self, replies, name="fake-model", effort=None):
        self.replies = replies
        self.name = name
        self.effort = effort
        self.calls = []

    def generate(self, system, question):
        self.calls.append((system, question))
        reply = self.replies[question]
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, ModelResponse):
            return reply
        text = reply if isinstance(reply, str) else json.dumps(reply)
        return ModelResponse(text=text, stop_reason="end_turn", model=self.name)
