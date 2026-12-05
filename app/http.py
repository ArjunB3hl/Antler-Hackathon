"""Request-body parsing and response formatting shared by every route.

Handlers call `read_json_object` explicitly, after authentication and any
resource and permission checks, so the spec's error order (401, 404, 403, 400,
409) is visible in each handler body.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from typing import TypeVar

from pydantic import BaseModel, ConfigDict, ValidationError
from starlette.requests import ClientDisconnect, Request

from app.errors import ApiError

MAX_JSON_BODY_BYTES = 1_048_576


class StrictBody(BaseModel):
    """Base class for every request body. The unknown-field policy lives here only."""

    model_config = ConfigDict(strict=True, extra="forbid")


BodyT = TypeVar("BodyT", bound=StrictBody)


def _invalid(message: str) -> ApiError:
    return ApiError(400, "validation_error", message)


def _too_large() -> ApiError:
    return ApiError(413, "payload_too_large", "Request body exceeds 1,048,576 bytes")


def _reject_constant(name: str) -> float:
    # Called by json.loads for NaN, Infinity and -Infinity, which JSON does not allow.
    raise ValueError("non-standard JSON constant")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("number out of range")
    return value


async def _read_capped_body(request: Request) -> bytes:
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            declared_size = int(declared)
        except ValueError:
            raise _invalid("Content-Length is not a number") from None
        if declared_size > MAX_JSON_BODY_BYTES:
            raise _too_large()
    body = bytearray()
    try:
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_JSON_BODY_BYTES:
                raise _too_large()
    except ClientDisconnect:
        raise _invalid("Request body was not received in full") from None
    return bytes(body)


def _has_unencodable_text(value: object) -> bool:
    """True if any string (key or value) holds a lone surrogate, which UTF-8 and Postgres reject."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            try:
                item.encode("utf-8")
            except UnicodeEncodeError:
                return True
        elif isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return False


def _describe(exc: ValidationError, model: type[StrictBody]) -> str:
    """Name the offending fields without echoing any submitted value or unknown key."""
    known = set(model.model_fields)
    problems: list[str] = []
    for error in exc.errors(include_input=False, include_context=False, include_url=False):
        kind = error["type"]
        field = error["loc"][0] if error["loc"] else None
        if kind == "extra_forbidden" or field not in known:
            problem = "the body contains an unexpected field"
        elif kind == "missing":
            problem = f"{field} is required"
        elif kind.endswith("_type"):
            problem = f"{field} has the wrong type"
        elif kind == "value_error":
            # Our own validators raise ValueError with fixed text that never includes the value.
            problem = f"{field} {error['msg'].removeprefix('Value error, ')}"
        else:
            problem = f"{field} is invalid"
        if problem not in problems:
            problems.append(problem)
    return "Invalid request body: " + "; ".join(problems)


async def read_json_object(request: Request, model: type[BodyT]) -> BodyT:
    """Read, decode and validate a JSON object body, or raise 400 or 413."""
    raw = await _read_capped_body(request)
    if not raw:
        raise _invalid("Request body must be a JSON object")
    try:
        data = json.loads(
            raw.decode("utf-8"),
            parse_constant=_reject_constant,
            parse_float=_finite_float,
        )
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise _invalid("Request body is not valid JSON") from None
    if not isinstance(data, dict):
        raise _invalid("Request body must be a JSON object")
    if _has_unencodable_text(data):
        raise _invalid("Request body contains text that is not valid Unicode")
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        raise _invalid(_describe(exc, model)) from None


def format_timestamp(value: datetime) -> str:
    """UTC, whole seconds, Z suffix: 2026-12-05T16:01:02Z."""
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
