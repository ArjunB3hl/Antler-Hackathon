"""The single owner of log output. Standard library only.

Every record leaves as exactly one line:
- control characters (CR, LF, ESC, ...) anywhere in the line are escaped;
- exceptions are rendered as their type, the types of any chained causes, the
  stack as file:line:function frames, and a short random error id; never their
  message, arguments, source lines or locals;
- a redaction pass masks `Bearer <...>` and `password=`/`password:` style values
  (including libpq connection-string fragments), in case a message ever holds one;
- records from the database driver (`psycopg`, `psycopg.pool`, and their children)
  are replaced by a fixed message per situation plus the exception TYPE only, so
  connection strings, host and user names and server messages never appear.

Requests are identified in logs by their route TEMPLATE (app.route_labels), never by
the path as sent: no raw path, path-parameter value or query string is logged.

uvicorn is started with LOGGING_CONFIG (see app/serve.py) and its own access log
is off; app.main writes one access line per request with `access_line`. The
migrator (app.migrate) applies the same configuration. Nothing else in the code
base configures logging.
"""

from __future__ import annotations

import logging
import re
import secrets
import time
import traceback
from types import TracebackType

MAX_LOGGED_LABEL = 200
MAX_FRAMES = 30
ALLOWED_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})

_BEARER = re.compile(r"(?i)\bbearer\s+[^\s,;]+")
_SECRET_FIELD = re.compile(
    r"""(?ix)
    (["']?\b(?:password|passwd|pwd)\b["']?\s*[:=]\s*)   # key and separator
    ("[^"]*"|'[^']*'|[^\s,;&]+)                         # quoted or bare value
    """
)


def new_error_id() -> str:
    return secrets.token_hex(4)


def escape_text(text: str, *, ascii_only: bool = False, backslash: bool = True) -> str:
    """Escape control characters, and backslashes unless told not to.

    With ascii_only, every non-ASCII character is escaped too. The formatter
    passes backslash=False because the values it receives (such as safe_label
    output) may already be escaped; control characters are what forge lines.
    """
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if backslash and ch == "\\":
            out.append("\\\\")
        elif code < 0x20 or 0x7F <= code <= 0x9F or ch in "  ":
            out.append(f"\\x{code:02x}" if code <= 0xFF else f"\\u{code:04x}")
        elif ascii_only and code > 0x7E:
            out.append(f"\\u{code:04x}" if code <= 0xFFFF else f"\\U{code:08x}")
        else:
            out.append(ch)
    return "".join(out)


def redact(text: str) -> str:
    text = _BEARER.sub("Bearer [REDACTED]", text)
    return _SECRET_FIELD.sub(lambda m: m.group(1) + "[REDACTED]", text)


def safe_method(method: str) -> str:
    return method if method in ALLOWED_METHODS else "OTHER"


def safe_label(label: str) -> str:
    """A route label fit for one log line: escaped to printable ASCII and truncated.

    Labels are route templates from the code or `<unmatched>`; this is defense in depth.
    """
    escaped = escape_text(label, ascii_only=True)
    if len(escaped) > MAX_LOGGED_LABEL:
        escaped = escaped[:MAX_LOGGED_LABEL] + "..."
    return escaped


def access_line(method: str, route: str, status: int | None, duration_ms: float) -> str:
    """Method (allow-listed), route template or `<unmatched>`, status, duration. Nothing else."""
    shown_status = str(status) if status is not None else "-"
    return f"{safe_method(method)} {safe_label(route)} {shown_status} {duration_ms:.1f}ms"


def _short_file(filename: str) -> str:
    parts = filename.replace("\\", "/").split("/")
    return "/".join(parts[-2:])


def describe_exception(
    exc_type: type[BaseException] | None,
    exc: BaseException | None,
    tb: TracebackType | None,
    error_id: str,
) -> str:
    """Type, cause types, file:line:function frames and the error id. No message, ever."""
    name = exc_type.__name__ if exc_type is not None else "UnknownError"
    chain: list[str] = []
    seen = {id(exc)}
    cause = (exc.__cause__ or exc.__context__) if exc is not None else None
    while cause is not None and id(cause) not in seen and len(chain) < 5:
        seen.add(id(cause))
        chain.append(type(cause).__name__)
        cause = cause.__cause__ or cause.__context__
    frames = traceback.extract_tb(tb)[-MAX_FRAMES:] if tb is not None else []
    rendered = " < ".join(
        f"{_short_file(f.filename)}:{f.lineno}:{f.name}" for f in reversed(frames)
    )
    caused_by = f" caused_by={','.join(chain)}" if chain else ""
    return f"error_id={error_id} exception={name}{caused_by} frames=[{rendered}]"


# Situations the database driver logs, matched on the record's message TEMPLATE (never
# on interpolated text). First match wins; anything else gets a generic label.
_DRIVER_SITUATIONS = (
    ("error connecting", "connection attempt failed"),
    ("reconnection", "reconnection attempt failed"),
    ("failed check", "connection failed its check"),
    ("error resetting", "resetting a connection failed"),
    ("rolling back", "rolling back a returned connection"),
    ("closing returned", "closing a returned connection"),
    ("discarding", "discarding a connection"),
    ("couldn't stop", "a background worker did not stop in time"),
    ("connect", "connection event"),
)


def _is_driver_logger(name: str) -> bool:
    return name == "psycopg" or name.startswith("psycopg.")


class DriverLogFilter(logging.Filter):
    """Replace every psycopg / psycopg.pool record with a fixed message and the exception type.

    `args`, `exc_info`, `exc_text` and `stack_info` are dropped, so nothing the driver
    interpolates (connection objects, connection strings, host and user names, server
    error text) can reach a handler. Attached to the root handler and to the driver's
    loggers; applying it twice changes nothing.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if not _is_driver_logger(record.name) or getattr(record, "gatehouse_sanitized", False):
            return True
        template = record.msg if isinstance(record.msg, str) else ""
        lowered = template.lower()
        situation = next(
            (label for needle, label in _DRIVER_SITUATIONS if needle in lowered),
            f"{record.levelname.lower()} event",
        )
        exc_type = None
        if record.exc_info and record.exc_info[0] is not None:
            exc_type = record.exc_info[0].__name__
        else:
            args = record.args if isinstance(record.args, tuple) else (record.args,)
            for arg in args:
                if isinstance(arg, BaseException):
                    exc_type = type(arg).__name__
                    break
        source = "database pool" if record.name.startswith("psycopg.pool") else "database driver"
        record.msg = f"{source}: {situation}" + (f" ({exc_type})" if exc_type else "")
        record.args = None
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        record.gatehouse_sanitized = True
        return True


class RedactFilter(logging.Filter):
    """Defense in depth on every handler: interpolate the message, then redact it."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # a bad format string must not leak or crash logging
            message = f"unformattable log message from {record.name}"
        record.msg = redact(message)
        record.args = None
        return True


class SafeFormatter(logging.Formatter):
    """One escaped, redacted line per record; exceptions rendered without their message."""

    converter = time.gmtime  # log timestamps in UTC

    def __init__(self) -> None:
        super().__init__(datefmt="%Y-%m-%dT%H:%M:%SZ")

    def format(self, record: logging.LogRecord) -> str:
        try:
            message = record.getMessage()
        except Exception:
            message = f"unformattable log message from {record.name}"
        line = f"{self.formatTime(record, self.datefmt)} {record.levelname} {record.name}: {message}"
        if record.exc_info and record.exc_info[0] is not None:
            error_id = getattr(record, "error_id", None) or new_error_id()
            line += " " + describe_exception(*record.exc_info, error_id=error_id)
        # Never fall back to logging's own exception text or stack rendering.
        record.exc_text = None
        record.stack_info = None
        return escape_text(redact(line), backslash=False)


LOGGING_CONFIG: dict = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        "driver": {"()": "app.logging_setup.DriverLogFilter"},
        "redact": {"()": "app.logging_setup.RedactFilter"},
    },
    "formatters": {"safe": {"()": "app.logging_setup.SafeFormatter"}},
    "handlers": {
        "stderr": {
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stderr",
            "formatter": "safe",
            # Order matters: the driver filter replaces the record before redaction formats it.
            "filters": ["driver", "redact"],
        }
    },
    "loggers": {
        "uvicorn": {"handlers": ["stderr"], "level": "INFO", "propagate": False},
        "uvicorn.error": {"level": "INFO"},
        # uvicorn's access line includes the query string; ours (gatehouse.access) does not.
        "uvicorn.access": {"handlers": [], "level": "CRITICAL", "propagate": False},
        # The driver's own records: warnings and above only, each replaced by a fixed message.
        "psycopg": {"level": "WARNING", "filters": ["driver"]},
        "psycopg.pool": {"filters": ["driver"]},
    },
    "root": {"handlers": ["stderr"], "level": "INFO"},
}
