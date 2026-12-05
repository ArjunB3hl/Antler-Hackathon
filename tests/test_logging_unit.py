"""Unit tests for app.logging_setup (stdlib only, no running stack needed).

Markers are random per test; assertions reduce to booleans so failure output
never needs to show them.
"""

from __future__ import annotations

import logging
import uuid

from app.logging_setup import RedactFilter, SafeFormatter, access_line, safe_path


def marker() -> str:
    return "MARK" + uuid.uuid4().hex


def render(msg: str, *args, exc_info=None, **extra) -> str:
    record = logging.LogRecord("gatehouse.test", logging.ERROR, __file__, 1, msg, args, exc_info)
    for key, value in extra.items():
        setattr(record, key, value)
    RedactFilter().filter(record)
    return SafeFormatter().format(record)


def raise_and_capture(message: str):
    def inner():
        raise ValueError(message)

    try:
        try:
            inner()
        except ValueError as exc:
            raise RuntimeError(message) from exc
    except RuntimeError:
        import sys

        return sys.exc_info()


def test_exception_message_never_appears_and_output_is_one_line():
    secret = marker()
    line = render("request failed", exc_info=raise_and_capture(f"{secret}\nTraceback (most recent call last):"), error_id="abcd1234")
    leaked = secret in line
    assert not leaked
    assert "\n" not in line and "\r" not in line
    assert "exception=RuntimeError" in line
    assert "caused_by=ValueError" in line
    assert "error_id=abcd1234" in line
    assert "tests/test_logging_unit.py:" in line and ":raise_and_capture]" in line
    assert "Traceback" not in line


def test_cr_lf_and_escape_in_values_are_escaped():
    line = render("user said %s", "first\r\nFAKE 2026 INFO forged line\x1b[31m")
    assert "\n" not in line and "\r" not in line and "\x1b" not in line
    assert "\\x0d\\x0a" in line and "\\x1b" in line


def test_bearer_token_is_redacted():
    secret = marker()
    line = render("header was %s", f"Authorization: Bearer {secret}")
    leaked = secret in line
    assert not leaked
    assert "Bearer [REDACTED]" in line


def test_password_fragments_are_redacted():
    secrets = [marker() for _ in range(4)]
    line = render(
        "dsn host=db password=%s user=x; json {\"password\": \"%s\"}; form password:%s; quoted password='%s'",
        *secrets,
    )
    leaked = any(s in line for s in secrets)
    assert not leaked
    assert "\n" not in line


def test_access_line_has_no_query_and_escapes_path():
    line = access_line("GET", "/api/me\nFAKE INFO forged", 200, 1.234)
    assert "\n" not in line
    assert line.startswith("GET /api/me\\x0aFAKE INFO forged 200 1.2ms")


def test_access_line_allow_lists_method_and_truncates_path():
    line = access_line("BREW\n", "/" + "a" * 500 + "é", None, 0.0)
    assert line.startswith("OTHER /")
    assert line.endswith(" - 0.0ms")
    assert len(safe_path("/" + "a" * 500)) == 203  # 200 characters plus "..."
    assert safe_path("/café") == "/caf\\u00e9"


def test_formatted_access_line_is_escaped_once():
    line = render("%s", access_line("GET", "/api/x\nforged\\y", 404, 0.1))
    assert "\n" not in line
    assert "GET /api/x\\x0aforged\\\\y 404 0.1ms" in line
