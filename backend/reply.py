"""The model's structured reply: one SQL query, one clarifying question, or a refusal.

REPLY_SCHEMA is sent to the API as the structured output format, so a live reply always matches
it. parse_reply still checks everything, because the fake model (and a refused or truncated live
response) can return anything.
"""
import json
from dataclasses import dataclass

from population import ALL, NONE, Population

REFUSAL_REASONS = (
    "unknown_field",            # a needed field is not in the exposed schema
    "outside_coverage",         # other years or places
    "unsupported_calculation",  # e.g. rates and percentages, not supported yet
    "out_of_scope",             # external data, predictions, causal claims, not about this data
    "unsafe_request",           # changing data, files, network, system metadata, bypassing rules
)
POPULATION_SCOPES = ("codes", "all", "none")


def _object(properties):
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


_STRINGS = {"type": "array", "items": {"type": "string"}}

REPLY_SCHEMA = _object({
    "reply": {"anyOf": [
        _object({
            "kind": {"type": "string", "const": "sql"},
            "sql": {"type": "string"},
            "population": _object({
                "scope": {"type": "string", "enum": list(POPULATION_SCOPES)},
                "action_taken": {"type": "array", "items": {"type": "integer"}},
            }),
            "assumptions": _STRINGS,
            "explanation": {"type": "string"},
        }),
        _object({
            "kind": {"type": "string", "const": "clarification"},
            "question": {"type": "string"},
            "options": _STRINGS,
        }),
        _object({
            "kind": {"type": "string", "const": "refusal"},
            "reason": {"type": "string", "enum": list(REFUSAL_REASONS)},
            "message": {"type": "string"},
        }),
    ]},
})


@dataclass(frozen=True)
class SqlReply:
    sql: str
    population: Population
    assumptions: tuple
    explanation: str
    kind: str = "sql"


@dataclass(frozen=True)
class ClarificationReply:
    question: str
    options: tuple
    kind: str = "clarification"


@dataclass(frozen=True)
class RefusalReply:
    reason: str
    message: str
    kind: str = "refusal"


class ReplyError(Exception):
    """The reply text is not valid JSON or does not match REPLY_SCHEMA."""


def _field(data, name, kind):
    if name not in data:
        raise ReplyError(f"missing field {name!r}")
    value = data[name]
    if kind is list:
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ReplyError(f"{name!r} must be a list of strings")
        return tuple(value)
    if not isinstance(value, kind) or (kind is str and not value.strip()):
        raise ReplyError(f"{name!r} must be a non-empty {kind.__name__}")
    return value


def _exact_keys(data, *names):
    extra = set(data) - set(names)
    if extra:
        raise ReplyError(f"unexpected fields {sorted(extra)}")


def _population(data):
    if not isinstance(data, dict):
        raise ReplyError("'population' must be an object")
    _exact_keys(data, "scope", "action_taken")
    scope = data.get("scope")
    codes = data.get("action_taken")
    if scope not in POPULATION_SCOPES:
        raise ReplyError(f"population scope must be one of {list(POPULATION_SCOPES)}")
    if not isinstance(codes, list) or not all(isinstance(c, int) and not isinstance(c, bool) for c in codes):
        raise ReplyError("population action_taken must be a list of integers")
    if scope == "codes":
        if not codes:
            raise ReplyError("population scope 'codes' needs at least one action_taken code")
        return Population("codes", tuple(sorted(set(codes))))
    if codes:
        raise ReplyError(f"population scope {scope!r} must have an empty action_taken list")
    return ALL if scope == "all" else NONE


def parse_reply(text):
    """Return a SqlReply, ClarificationReply or RefusalReply, or raise ReplyError."""
    if not isinstance(text, str) or not text.strip():
        raise ReplyError("the reply is empty")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        raise ReplyError(f"the reply is not valid JSON: {error.msg}")
    if not isinstance(data, dict) or set(data) != {"reply"} or not isinstance(data["reply"], dict):
        raise ReplyError("the reply must be an object with a single 'reply' object")
    reply = data["reply"]
    kind = reply.get("kind")

    if kind == "sql":
        _exact_keys(reply, "kind", "sql", "population", "assumptions", "explanation")
        if "population" not in reply:
            raise ReplyError("missing field 'population'")
        return SqlReply(
            sql=_field(reply, "sql", str),
            population=_population(reply["population"]),
            assumptions=_field(reply, "assumptions", list),
            explanation=_field(reply, "explanation", str),
        )
    if kind == "clarification":
        _exact_keys(reply, "kind", "question", "options")
        return ClarificationReply(question=_field(reply, "question", str),
                                  options=_field(reply, "options", list))
    if kind == "refusal":
        _exact_keys(reply, "kind", "reason", "message")
        reason = _field(reply, "reason", str)
        if reason not in REFUSAL_REASONS:
            raise ReplyError(f"refusal reason must be one of {list(REFUSAL_REASONS)}")
        return RefusalReply(reason=reason, message=_field(reply, "message", str))
    raise ReplyError("'kind' must be 'sql', 'clarification' or 'refusal'")
